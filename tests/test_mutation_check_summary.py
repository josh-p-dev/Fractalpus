"""Focused unit and CLI tests for mutation_check.py --summary output."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks import mutation_check  # noqa: E402


def test_emit_summary_json_compact_sorted_and_exact_keys(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {
        "status": "killed",
        "file": str(REPO_ROOT / "scripts" / "example.py"),
        "killed": True,
        "survived": False,
        "restored": True,
        "baseline_rc": 0,
        "mutated_rc": 1,
        "sha256_before": "abc",
        "sha256_after": "abc",
        "message": "should be omitted in summary",
    }

    mutation_check._emit(payload, as_json=True, summary=True)
    out = capsys.readouterr().out
    assert out.endswith("\n")
    line = out[:-1]
    assert "\n" not in line
    assert "\r" not in line

    parsed = json.loads(line)
    expected_keys = [
        "baseline_rc",
        "file",
        "killed",
        "mutated_rc",
        "restored",
        "status",
        "survived",
    ]
    assert list(parsed.keys()) == expected_keys
    assert line == json.dumps(parsed, separators=(",", ":"), sort_keys=True)
    assert parsed["status"] == "killed"
    assert parsed["killed"] is True
    assert parsed["survived"] is False
    assert parsed["restored"] is True
    assert parsed["baseline_rc"] == 0
    assert parsed["mutated_rc"] == 1


def test_emit_summary_json_includes_optional_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {
        "status": "error",
        "file": "/tmp/missing.py",
        "killed": False,
        "survived": False,
        "restored": False,
        "baseline_rc": None,
        "mutated_rc": None,
        "error": "Target file does not exist",
    }

    mutation_check._emit(payload, as_json=True, summary=True)
    out = capsys.readouterr().out
    line = out.rstrip("\r\n")
    assert "\n" not in line
    parsed = json.loads(line)
    assert list(parsed.keys()) == [
        "baseline_rc",
        "error",
        "file",
        "killed",
        "mutated_rc",
        "restored",
        "status",
        "survived",
    ]
    assert parsed["error"] == "Target file does not exist"


def test_emit_summary_human_readable_single_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {
        "status": "killed",
        "file": str(REPO_ROOT / "scripts" / "target.py"),
        "killed": True,
        "survived": False,
        "restored": True,
        "baseline_rc": 0,
        "mutated_rc": 1,
        "error": "boom",
    }

    mutation_check._emit(payload, as_json=False, summary=True)
    out = capsys.readouterr().out
    assert out.endswith("\n")
    line = out[:-1]
    assert "\n" not in line
    assert line == (
        "[mutation_check] status=killed file=target.py killed=True "
        "survived=False restored=True baseline_rc=0 mutated_rc=1 error=boom"
    )


def test_cli_isolated_mode_help() -> None:
    proc = subprocess.run(
        [sys.executable, "-I", "benchmarks/mutation_check.py", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    assert "--summary" in proc.stdout
    assert "--json" in proc.stdout


def test_cli_isolated_mode_summary_json_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.py"
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "benchmarks/mutation_check.py",
            "--file",
            str(missing),
            "--find",
            "foo",
            "--replace",
            "bar",
            "--cmd",
            "python -c 'pass'",
            "--summary",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    lines = proc.stdout.splitlines()
    assert len(lines) == 1
    line = lines[0]
    assert '"status":"error"' in line
    parsed = json.loads(line)
    assert parsed["status"] == "error"
    assert "error" in parsed and parsed["error"]


def test_emit_summary_json_truncates_long_error_below_2048_bytes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {
        "status": "error",
        "file": str(REPO_ROOT / "scripts" / "target.py"),
        "killed": False,
        "survived": False,
        "restored": False,
        "baseline_rc": None,
        "mutated_rc": None,
        "error": "x" * 3500,
    }

    mutation_check._emit(payload, as_json=True, summary=True)
    out = capsys.readouterr().out
    line = out.rstrip("\r\n")
    assert "\n" not in line
    assert len(line.encode("utf-8")) < 2048
    parsed = json.loads(line)
    assert parsed.get("truncated") is True
