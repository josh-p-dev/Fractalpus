"""Tests for --github-summary in fractalpus.ci_local and ci.yml integration."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from fractalpus import ci_local

REPO_ROOT = Path(__file__).resolve().parent.parent


def _fake_receipt() -> dict[str, Any]:
    return {
        "repo_root": str(REPO_ROOT),
        "base_ref": "origin/main",
        "workflow": {"exists": True, "jobs": ["fast-gate"], "default_pytest_targets": ["tests"]},
        "changed_files": ["fractalpus/ci_local.py", "tests/test_w32b_ci_local_summary.py"],
        "pytest_targets": ["tests/test_w32b_ci_local_summary.py"],
        "selection_reason": "unit test",
        "xdist_available": False,
        "dry_run": True,
        "passed": True,
        "total_duration_seconds": 0.0,
        "steps": [],
        "elegance": {
            "elegance_score": 98,
            "p1_count": 0,
            "p2_count": 1,
            "files_checked": 2,
            "strict": False,
            "ok": True,
        },
    }


def test_format_github_step_summary_contains_fields() -> None:
    md = ci_local.format_github_step_summary(_fake_receipt())
    assert "origin/main" in md
    assert "| Changed files | 2 |" in md
    assert "tests/test_w32b_ci_local_summary.py" in md
    assert "| Fallback full suite | `False` |" in md
    assert "Elegance (warn)" in md
    assert "score=98" in md
    assert "files=2" in md
    assert "p1=0" in md
    assert "p2=1" in md


def test_github_summary_uses_env_var(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    monkeypatch.setattr(ci_local, "run_fast_gate", lambda **_: _fake_receipt())

    rc = ci_local.main(["--dry-run", "--github-summary"])
    assert rc == 0
    content = summary_file.read_text(encoding="utf-8")
    assert "Fractalpus CI-Local Summary" in content
    assert "| Changed files | 2 |" in content
    assert "Elegance (warn)" in content


def test_github_summary_explicit_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    summary_file = tmp_path / "custom_summary.md"
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(ci_local, "run_fast_gate", lambda **_: _fake_receipt())

    rc = ci_local.main(["--dry-run", "--github-summary", str(summary_file)])
    assert rc == 0
    content = summary_file.read_text(encoding="utf-8")
    assert "tests/test_w32b_ci_local_summary.py" in content


def test_github_summary_fail_soft_when_env_unset(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(ci_local, "run_fast_gate", lambda **_: _fake_receipt())

    rc = ci_local.main(["--dry-run", "--github-summary"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "Warning:" in captured.err


def test_github_summary_fail_soft_when_unwritable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(ci_local, "run_fast_gate", lambda **_: _fake_receipt())

    rc = ci_local.main(["--dry-run", "--github-summary", str(tmp_path)])
    captured = capsys.readouterr()
    assert rc == 0
    assert "Warning:" in captured.err


def test_json_stdout_unchanged_with_github_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expected = _fake_receipt()
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(ci_local, "run_fast_gate", lambda **_: expected)

    rc = ci_local.main(["--dry-run", "--json", "--github-summary"])
    captured = capsys.readouterr()
    assert rc == 0
    assert json.loads(captured.out) == expected
    assert "Warning:" in captured.err


def test_ci_workflow_advisory_step_uses_github_summary() -> None:
    ci_yml = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    text = ci_yml.read_text(encoding="utf-8")
    step_name = "Run ci-local incremental & elegance preflight (advisory)"
    pattern = re.compile(
        rf"^\s*-\s+name:\s+{re.escape(step_name)}\s*\n(.*?)(?=^\s*-\s+name:|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    matches = pattern.findall(text)
    assert len(matches) == 1
    block = matches[0]
    assert re.search(r"^\s*continue-on-error:\s*true\s*$", block, re.MULTILINE)
    run_match = re.search(r"^\s*run:\s*(.+)$", block, re.MULTILINE)
    assert run_match is not None
    assert "--github-summary" in run_match.group(1)
