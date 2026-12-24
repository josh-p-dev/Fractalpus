"""Unit tests for the --summary compact output flag on scripts/live_activation_verify.py."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import live_activation_verify as lav  # noqa: E402


def _make_receipt(
    *,
    activated_live: bool = True,
    file_checks: list[dict[str, str]] | None = None,
    canary_passed: bool = True,
    failure_reasons: list[str] | None = None,
) -> dict[str, object]:
    return {
        "activated_live": activated_live,
        "file_checks": file_checks
        if file_checks is not None
        else [
            {"path": "a.py", "status": "matched"},
            {"path": "b.py", "status": "deleted_absent"},
        ],
        "canary": {"passed": canary_passed},
        "failure_reasons": failure_reasons if failure_reasons is not None else [],
    }


def test_build_parser_has_summary_flag() -> None:
    parser = lav.build_parser()
    args = parser.parse_args(["--summary"])
    assert args.summary is True
    default_args = parser.parse_args([])
    assert default_args.summary is False


def test_summary_outputs_compact_single_line_json_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    receipt = _make_receipt(activated_live=True, canary_passed=True)
    with patch.object(lav, "verify_activation", return_value=receipt):
        rc = lav.main(["--summary"])

    assert rc == 0
    out = capsys.readouterr().out
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert len(out.encode("utf-8")) < 2048
    payload = json.loads(lines[0])
    assert payload == {
        "activated_live": True,
        "pass_count": 2,
        "fail_count": 0,
        "skip_count": 0,
        "canary_passed": True,
        "failing_checks": [],
    }
    assert not (tmp_path / "ACTIVATION_RECEIPT.json").exists()


def test_summary_outputs_counts_and_failing_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    receipt = _make_receipt(
        activated_live=False,
        file_checks=[
            {"path": "ok.py", "status": "matched"},
            {"path": "skip.py", "status": "skipped"},
            {"path": "bad.py", "status": "mismatch"},
        ],
        canary_passed=False,
        failure_reasons=["mismatch:bad.py", "canary_failed"],
    )
    with patch.object(lav, "verify_activation", return_value=receipt):
        rc = lav.main(["--summary"])

    assert rc == 1
    out = capsys.readouterr().out
    payload = json.loads(out.strip())
    assert payload == {
        "activated_live": False,
        "pass_count": 1,
        "fail_count": 1,
        "skip_count": 1,
        "canary_passed": False,
        "failing_checks": ["mismatch:bad.py", "canary_failed"],
    }


def test_default_output_writes_receipt_and_no_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    receipt = _make_receipt(activated_live=True)
    with patch.object(lav, "verify_activation", return_value=receipt):
        rc = lav.main([])

    assert rc == 0
    assert capsys.readouterr().out == ""
    assert (tmp_path / "ACTIVATION_RECEIPT.json").exists()


def test_json_output_takes_precedence_over_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    receipt = _make_receipt(activated_live=True)
    with patch.object(lav, "verify_activation", return_value=receipt):
        rc = lav.main(["--json", "--summary"])

    assert rc == 0
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert "file_checks" in parsed
    assert "pass_count" not in parsed


def test_summary_reads_files_key_from_real_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    receipt = {
        "activated_live": False,
        "files": [
            {"path": "a.py", "status": "matched"},
            {"path": "b.py", "status": "missing_runtime"},
            {"path": "c.py", "status": "skipped"},
        ],
        "canary": {"passed": False},
        "failure_reasons": ["missing_runtime:b.py", "canary_failed"],
    }
    with patch.object(lav, "verify_activation", return_value=receipt):
        rc = lav.main(["--summary"])

    assert rc == 1
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload == {
        "activated_live": False,
        "pass_count": 1,
        "fail_count": 1,
        "skip_count": 1,
        "canary_passed": False,
        "failing_checks": ["missing_runtime:b.py", "canary_failed"],
    }

