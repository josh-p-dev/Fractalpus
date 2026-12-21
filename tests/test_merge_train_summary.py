"""Unit tests for merge_train.py run --summary compact JSON output flag."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import merge_train  # noqa: E402


def _sample_receipt(*, status: str = "pass", error_summary: str = "") -> dict:
    return {
        "status": status,
        "base": "main",
        "branches": ["feat/a", "feat/b"],
        "clean_branches": ["feat/a", "feat/b"] if status == "pass" else ["feat/a"],
        "culprit_branches": [] if status == "pass" else ["feat/b"],
        "failure_stage": None if status == "pass" else "tests",
        "risk_score": 2,
        "high_risk_files": ["scripts/merge_train.py"],
        "ast_findings": [{"kind": "sig_change"}],
        "test_returncode": 0 if status == "pass" else 1,
        "bisect_steps": 0 if status == "pass" else 2,
        "leaked_worktrees": 0,
        "leaked_refs": 0,
        "error_summary": error_summary,
    }


def test_build_parser_has_run_summary_flag() -> None:
    parser = merge_train.build_parser()
    args = parser.parse_args(["run", "--branches", "feat/a", "--summary"])
    assert args.command == "run"
    assert args.summary is True
    assert args.json is False


def test_run_summary_outputs_compact_single_line_json(capsys: pytest.CaptureFixture[str]) -> None:
    receipt = _sample_receipt(status="pass")
    with mock.patch.object(merge_train, "run_merge_train", return_value=receipt):
        rc = merge_train.main(["run", "--branches", "feat/a", "feat/b", "--base", "main", "--summary"])

    assert rc == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) < 2048

    data = json.loads(lines[0])
    assert data == {
        "status": "pass",
        "base": "main",
        "branch_count": 2,
        "clean_count": 2,
        "culprit_count": 0,
        "failure_stage": None,
        "risk_score": 2,
        "high_risk_count": 1,
        "ast_findings_count": 1,
        "test_returncode": 0,
        "bisect_steps": 0,
        "leaked_worktrees": 0,
        "leaked_refs": 0,
    }


def test_run_summary_includes_truncated_error_summary(capsys: pytest.CaptureFixture[str]) -> None:
    long_err = "E" * 350
    receipt = _sample_receipt(status="fail", error_summary=long_err)
    with mock.patch.object(merge_train, "run_merge_train", return_value=receipt):
        rc = merge_train.main(["run", "--branches", "feat/a", "feat/b", "--summary"])

    assert rc == 1
    data = json.loads(capsys.readouterr().out.strip())
    assert data["status"] == "fail"
    assert data["culprit_count"] == 1
    assert data["error_summary"] == "E" * 200


def test_run_default_output_unchanged(capsys: pytest.CaptureFixture[str]) -> None:
    receipt = _sample_receipt(status="pass")
    with mock.patch.object(merge_train, "run_merge_train", return_value=receipt):
        rc = merge_train.main(["run", "--branches", "feat/a", "feat/b", "--base", "main"])

    assert rc == 0
    out = capsys.readouterr().out
    assert out.strip() == merge_train._format_human_summary(receipt)


def test_run_json_output_takes_precedence_over_summary(capsys: pytest.CaptureFixture[str]) -> None:
    receipt = _sample_receipt(status="pass")
    with mock.patch.object(merge_train, "run_merge_train", return_value=receipt):
        rc = merge_train.main(["run", "--branches", "feat/a", "feat/b", "--json", "--summary"])

    assert rc == 0
    out = capsys.readouterr().out
    assert json.loads(out) == receipt
    assert len(out.splitlines()) > 1
