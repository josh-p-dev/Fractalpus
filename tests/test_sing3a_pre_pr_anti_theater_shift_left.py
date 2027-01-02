"""Tests for SING-3A (#9726): shift anti_theater_guard.py left into pre-pr-verify."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.smartscripts import fleet_dispatch_cell
from fractalpus.smartscripts.pre_pr_reachability_cell import (
    ANTI_THEATER_SCRIPT_REL,
    format_anti_theater_failure,
    run_pre_pr_anti_theater_gate,
)
from fractalpus.smartscripts.runtime import SmartScriptExecutionReceipt
from fractalpus.smartscripts.unified_dispatcher import UnifiedDispatchReceipt

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_fake_repo(tmp_path: Path, *, with_script: bool = True) -> Path:
    if with_script:
        script = tmp_path / ANTI_THEATER_SCRIPT_REL
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# synthetic placeholder\n", encoding="utf-8")
    return tmp_path


def _init_real_git_repo_with_guard(tmp_path: Path) -> Path:
    """Create a minimal git repo with the real anti_theater_guard.py and helpers."""
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    for name in ("anti_theater_guard.py", "_gate_cli.py", "_quality_gate_cli.py"):
        src = _REPO_ROOT / "scripts" / name
        if src.is_file():
            shutil.copy2(src, scripts_dir / name)

    pkg = tmp_path / "fractalpus"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "clean_mod.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.email", "ci@example.invalid"],
        ["git", "config", "user.name", "ci-test"],
        ["git", "add", "."],
        ["git", "commit", "-m", "initial"],
    ):
        subprocess.run(cmd, cwd=str(tmp_path), check=True, capture_output=True, text=True)
    return tmp_path


class _DummyRuntime:
    def __init__(self, **kwargs: Any) -> None:
        self.called = False

    def run(self, skill_id: str, inputs: dict[str, Any], **kwargs: Any) -> SmartScriptExecutionReceipt:
        self.called = True
        return SmartScriptExecutionReceipt(
            receipt_id="rec-sing3a",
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


def test_real_guard_clean_diff_passes_fast(tmp_path: Path) -> None:
    repo = _init_real_git_repo_with_guard(tmp_path)
    (repo / "fractalpus" / "clean_mod.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b + 0\n",
        encoding="utf-8",
    )

    verdict = run_pre_pr_anti_theater_gate(repo, timeout_seconds=30.0)
    assert verdict["ok"] is True, verdict["raw_summary"]
    assert verdict["skipped"] is False
    assert verdict["exit_code"] == 0
    assert verdict["findings_count"] == 0
    assert verdict["findings"] == []
    assert isinstance(verdict["elapsed_ms"], float)
    assert verdict["elapsed_ms"] >= 0.0
    assert "PASS" in verdict["raw_summary"]


def test_real_guard_catches_synthetic_theater_violation(tmp_path: Path) -> None:
    repo = _init_real_git_repo_with_guard(tmp_path)
    bad_file = repo / "fractalpus" / "bad_metrics.py"
    bad_file.write_text(
        'def get_metrics() -> dict[str, int]:\n    return {"focus_theft_events": 0}\n',
        encoding="utf-8",
    )

    verdict = run_pre_pr_anti_theater_gate(repo, timeout_seconds=15.0)
    assert verdict["ok"] is False
    assert verdict["skipped"] is False
    assert verdict["exit_code"] == 1
    assert verdict["findings_count"] >= 1
    rules = {item["rule"] for item in verdict["findings"]}
    assert "hardcoded_zero_safety_metric" in rules
    formatted = format_anti_theater_failure(verdict)
    assert "bad_metrics.py:2" in formatted
    assert "hardcoded_zero_safety_metric" in formatted


def test_unit_uses_real_git_diff_and_diff_base_flags(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    captured: list[str] = []

    def _runner(cmd: list[str], *, cwd: Path, timeout_seconds: float) -> SimpleNamespace:
        captured.extend(cmd)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "scanned_files": 2,
                    "findings": [],
                    "parse_errors": [],
                    "organ_wiring_gate": {"passed": True, "findings": []},
                }
            ),
            stderr="",
        )

    verdict = run_pre_pr_anti_theater_gate(repo, base_ref="origin/main", runner=_runner)
    assert "--strict" in captured
    assert "--json" in captured
    assert "--git-diff" in captured
    assert "--changed-only" not in captured
    assert "--base" in captured
    assert "--diff-base" in captured
    assert verdict["ok"] is True
    assert verdict["skipped"] is False
    assert verdict["findings_count"] == 0


def test_organ_wiring_gate_failure_fails_closed(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)

    def _runner(cmd: list[str], *, cwd: Path, timeout_seconds: float) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=1,
            stdout=json.dumps(
                {
                    "scanned_files": 1,
                    "findings": [
                        {
                            "rule": "organ_wiring_gate_unavailable",
                            "file": "scripts/check_organ_wiring.py",
                            "line": 1,
                            "message": "missing wiring",
                        }
                    ],
                    "parse_errors": [],
                    "organ_wiring_gate": {"passed": False, "findings": []},
                }
            ),
            stderr="",
        )

    verdict = run_pre_pr_anti_theater_gate(repo, base_ref="origin/main", runner=_runner)
    assert verdict["ok"] is False
    assert verdict["skipped"] is False
    assert verdict["findings_count"] == 1
    assert verdict["organ_wiring_gate"] is not None
    assert verdict["organ_wiring_gate"]["passed"] is False


def test_explicit_skip_records_skipped_never_ok_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    direct = run_pre_pr_anti_theater_gate(tmp_path, skip_anti_theater=True)
    assert direct["skipped"] is True
    assert direct["ok"] is not True
    assert direct["ok"] is None
    assert direct["skip_reason"] == "skip_anti_theater=True"

    def _must_not_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("anti_theater_guard must not execute when skip_anti_theater=True")

    monkeypatch.setattr(fleet_dispatch_cell, "run_pre_pr_anti_theater_gate", _must_not_run)

    d_receipt = fleet_dispatch_cell.dispatch_smartscript(
        "pre-pr-verify",
        {
            "repo_root": str(tmp_path),
            "skip_reachability_gate": True,
            "skip_anti_theater": True,
        },
        dispatcher_cls=_DummyDispatcher,
    )
    assert d_receipt.ok is True
    d_gate = d_receipt.output["anti_theater_gate"]
    assert d_gate["skipped"] is True
    assert d_gate["ok"] is not True
    assert d_gate["ok"] is None

    r_receipt = fleet_dispatch_cell.run_fleet_script(
        "pre-pr-verify",
        {
            "repo_root": str(tmp_path),
            "skip_reachability_gate": True,
            "skip_anti_theater": True,
        },
        store_dir=tmp_path / "store",
        materialize_skill_fn=lambda *a, **k: None,
        runtime_cls=_DummyRuntime,
    )
    assert r_receipt.success is True
    r_gate = r_receipt.outputs["anti_theater_gate"]
    assert r_gate["skipped"] is True
    assert r_gate["ok"] is not True
    assert r_gate["ok"] is None


def test_absent_script_skips_honestly_without_ok_true(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path, with_script=False)
    verdict = run_pre_pr_anti_theater_gate(repo)
    assert verdict["skipped"] is True
    assert verdict["ok"] is not True
    assert verdict["ok"] is None
    assert "not present" in str(verdict["skip_reason"])


def test_timeout_and_invalid_json_fail_closed(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)

    def _timeout(cmd: list[str], *, cwd: Path, timeout_seconds: float) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout_seconds)

    t_verdict = run_pre_pr_anti_theater_gate(repo, timeout_seconds=1.0, runner=_timeout)
    assert t_verdict["ok"] is False
    assert t_verdict["skipped"] is False
    assert "timed out" in t_verdict["raw_summary"]

    def _bad_json(cmd: list[str], *, cwd: Path, timeout_seconds: float) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="{broken", stderr="err")

    j_verdict = run_pre_pr_anti_theater_gate(repo, runner=_bad_json)
    assert j_verdict["ok"] is False
    assert j_verdict["skipped"] is False
    assert "invalid JSON" in j_verdict["raw_summary"]


def test_dispatch_and_run_fleet_fail_closed_on_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_gate(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "elapsed_ms": 18.4,
            "exit_code": 1,
            "findings_count": 1,
            "findings": [
                {
                    "rule": "hardcoded_zero_safety_metric",
                    "file": "fractalpus/bad_metrics.py",
                    "line": 2,
                    "message": "hardcoded zero safety metric",
                }
            ],
            "parse_errors": [],
            "raw_summary": "anti_theater_gate: FAIL | findings=1",
            "skipped": False,
            "skip_reason": None,
            "organ_wiring_gate": None,
        }

    monkeypatch.setattr(fleet_dispatch_cell, "run_pre_pr_anti_theater_gate", _fake_gate)

    d_receipt = fleet_dispatch_cell.dispatch_smartscript(
        "pre-pr-verify",
        {"repo_root": str(tmp_path), "skip_reachability_gate": True},
        dispatcher_cls=_DummyDispatcher,
    )
    assert d_receipt.ok is False
    assert d_receipt.error_code == "anti_theater_gate_failed"
    assert "fractalpus/bad_metrics.py:2" in d_receipt.error
    assert "hardcoded_zero_safety_metric" in d_receipt.error
    assert d_receipt.output["anti_theater_gate"]["ok"] is False

    r_receipt = fleet_dispatch_cell.run_fleet_script(
        "pre-pr-verify",
        {"repo_root": str(tmp_path), "skip_reachability_gate": True},
        store_dir=tmp_path / "store",
        materialize_skill_fn=lambda *a, **k: None,
        runtime_cls=_DummyRuntime,
    )
    assert r_receipt.success is False
    assert r_receipt.error_details is not None
    assert r_receipt.error_details["error_code"] == "anti_theater_gate_failed"
    assert "fractalpus/bad_metrics.py:2" in r_receipt.fallback_reason
    assert r_receipt.outputs["anti_theater_gate"]["ok"] is False
