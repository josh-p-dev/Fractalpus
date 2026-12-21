"""Standalone tests for the --summary CLI flag on scripts/rsi_propose.py."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "rsi_propose.py"


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_help_includes_summary_flag() -> None:
    proc = _run_cli("--help")
    assert proc.returncode == 0, proc.stderr
    assert "--summary" in proc.stdout


def test_self_test_summary_single_line_json() -> None:
    proc = _run_cli("--self-test", "--summary")
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1, f"Expected single line, got {len(lines)}: {proc.stdout!r}"
    payload = json.loads(lines[0])
    assert payload.get("self_test") == "PASS"


def test_ops_dir_summary_single_line_json(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir()
    proc = _run_cli("--ops-dir", str(ops_dir), "--summary")
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1, f"Expected single line, got {len(lines)}: {proc.stdout!r}"
    payload = json.loads(lines[0])
    for key in ("total_raw_events", "total_filtered_findings", "scar_count", "epic_count"):
        assert key in payload, f"Missing summary key {key!r} in {payload!r}"


def test_ops_dir_default_outputs_markdown(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir()
    proc = _run_cli("--ops-dir", str(ops_dir))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.lstrip().startswith("#")


def test_ops_dir_json_outputs_indented_full_report(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir()
    proc = _run_cli("--ops-dir", str(ops_dir), "--json")
    assert proc.returncode == 0, proc.stderr
    assert len(proc.stdout.strip().splitlines()) > 1
    payload = json.loads(proc.stdout)
    assert "summary" in payload
    assert "plan" in payload
