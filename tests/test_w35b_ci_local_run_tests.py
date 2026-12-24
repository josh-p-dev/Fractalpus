"""Unit tests for --run-tests changed unit test execution in fractalpus.ci_local."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus import ci_local
from fractalpus import incremental_ci


def _make_test_file(repo: Path, rel_path: str, body: str = "def test_ok():\n    assert True\n") -> Path:
    path = repo / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_changed_without_run_tests_runs_no_test_subprocesses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_test_file(tmp_path, "tests/test_alpha.py")
    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _r, b: b)
    monkeypatch.setattr(incremental_ci, "discover_changed_files_checked", lambda _r, _b: (["tests/test_alpha.py"], None))
    monkeypatch.setattr(
        incremental_ci,
        "select_affected_tests",
        lambda _r, _c, force_all=False: {
            "changed_files": ["tests/test_alpha.py"],
            "selected_tests": ["tests/test_alpha.py"],
            "fallback_full_suite": False,
            "rationale": "unit test",
        },
    )

    calls: list[Any] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: calls.append((a, kw)),
    )

    rc = ci_local.main(["--repo", str(tmp_path), "--changed", "--json"])
    assert rc == 0
    assert calls == []
    payload = json.loads(capsys.readouterr().out)
    assert "run_tests" not in payload


def test_changed_run_tests_runs_ast_selected_and_dry_run_skips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_test_file(tmp_path, "fractalpus/__init__.py", "")
    _make_test_file(tmp_path, "fractalpus/alpha.py", "VAL = 1\n")
    _make_test_file(tmp_path, "tests/test_alpha.py", "from fractalpus.alpha import VAL\ndef test_a(): assert VAL == 1\n")
    _make_test_file(tmp_path, "tests/test_unrelated.py", "def test_u(): pass\n")

    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _r, b: b)
    monkeypatch.setattr(
        incremental_ci,
        "discover_changed_files_checked",
        lambda _r, _b: (["fractalpus/alpha.py"], None),
    )

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # Dry-run runs zero test subprocesses
    rc_dry = ci_local.main(["--repo", str(tmp_path), "--changed", "--run-tests", "--dry-run", "--json"])
    assert rc_dry == 0
    assert seen_cmds == []
    capsys.readouterr()

    # Non-dry-run runs AST-selected test even when only fractalpus/alpha.py changed
    rc = ci_local.main(["--repo", str(tmp_path), "--changed", "--run-tests", "--json"])
    assert rc == 0
    assert any(cmd[-1] == "tests/test_alpha.py" for cmd in seen_cmds)
    assert not any(cmd[-1] == "tests/test_unrelated.py" for cmd in seen_cmds)


def test_discover_changed_unit_tests_filters_existing_test_files(tmp_path: Path) -> None:
    _make_test_file(tmp_path, "tests/test_one.py")
    _make_test_file(tmp_path, "tests/helper.py", "X = 1\n")
    _make_test_file(tmp_path, "src/test_other.py")
    found = ci_local.discover_changed_unit_tests(
        tmp_path,
        [
            "tests/test_one.py",
            "tests/test_one.py",
            "tests/test_missing.py",
            "tests/helper.py",
            "src/test_other.py",
            "README.md",
        ],
    )
    assert found == ["tests/test_one.py"]


def test_run_changed_unit_tests_isolated_pass_fail_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _make_test_file(tmp_path, "tests/test_pass.py")
    _make_test_file(tmp_path, "tests/test_fail.py")
    _make_test_file(tmp_path, "tests/test_slow.py")

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        assert kwargs.get("timeout") == 12.5
        target = cmd[-1]
        if target == "tests/test_pass.py":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if target == "tests/test_fail.py":
            return subprocess.CompletedProcess(cmd, 1, "", "failed")
        raise subprocess.TimeoutExpired(cmd, timeout=12.5)

    monkeypatch.setattr(subprocess, "run", fake_run)

    summary = ci_local.run_changed_unit_tests(
        tmp_path,
        ["tests/test_pass.py", "tests/test_fail.py", "tests/test_slow.py"],
        timeout_seconds=12.5,
    )
    assert seen_cmds == [
        [sys.executable, "-m", "pytest", "-q", "tests/test_pass.py"],
        [sys.executable, "-m", "pytest", "-q", "tests/test_fail.py"],
        [sys.executable, "-m", "pytest", "-q", "tests/test_slow.py"],
    ]
    assert summary["total"] == 3
    assert summary["passed"] == 1
    assert summary["failed"] == 1
    assert summary["timed_out"] == 1
    assert summary["ok"] is False
    assert [r["status"] for r in summary["results"]] == ["pass", "fail", "timeout"]
    assert summary["results"][1]["exit_code"] == 1
    assert summary["results"][2]["timed_out"] is True


def test_summary_line_and_github_summary_row() -> None:
    rt = {
        "total": 2,
        "passed": 1,
        "failed": 1,
        "timed_out": 0,
        "timeout_seconds": 30.0,
        "ok": False,
        "results": [],
    }
    line = ci_local.format_run_tests_summary(rt)
    assert line == "Changed unit tests: FAIL | total=2 | passed=1 | failed=1 | timed_out=0"

    md = ci_local.format_github_step_summary(
        {
            "base_ref": "origin/main",
            "changed_files": ["tests/test_a.py", "tests/test_b.py"],
            "selected_tests": ["tests/test_a.py", "tests/test_b.py"],
            "fallback_full_suite": False,
            "run_tests": rt,
        }
    )
    assert "| Changed unit tests | FAIL (total=2, passed=1, failed=1, timed_out=0) |" in md
