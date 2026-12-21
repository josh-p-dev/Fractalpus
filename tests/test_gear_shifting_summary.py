"""Standalone unit tests for `gear_shifting --summary` output mode."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import gear_shifting


def test_summary_resolve_compact_single_line_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = gear_shifting.main(["--summary"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert len(raw.encode("utf-8")) < 2048
    assert data["mode"] == "resolve"
    assert data["gear"] == "cruise"
    assert data["scope"] == "org"
    assert "models_primary" in data
    assert data["clamped"] is False
    assert data["override"] is False


def test_summary_explain_compact_single_line_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = gear_shifting.main(["--explain", "--summary"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert len(raw.encode("utf-8")) < 2048
    assert data["mode"] == "explain"
    assert "budget_multiplier" in data
    assert data["gear"] == "cruise"
    assert data["scope"] == "org"


def test_summary_with_requested_gear_clamped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = gear_shifting.main(["--requested-gear", "overdrive", "--summary"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert data["clamped"] is True
    assert data["gear"] == "high"
    assert data["reason"] == "autonomous_shift_clamped"


def test_summary_with_override(capsys: pytest.CaptureFixture[str]) -> None:
    rc = gear_shifting.main(
        ["--requested-gear", "overdrive", "--override", "--summary"]
    )
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert data["override"] is True
    assert data["gear"] == "overdrive"
    assert data["reason"] == "explicit_override"


def test_default_and_table_backward_compatible(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_default = gear_shifting.main([])
    out_default = capsys.readouterr().out
    assert rc_default == 0
    assert len(out_default.splitlines()) > 1
    payload_default = json.loads(out_default)
    assert "rationale" in payload_default
    assert "models" in payload_default

    rc_table = gear_shifting.main(["--format", "table"])
    out_table = capsys.readouterr().out
    assert rc_table == 0
    header = out_table.splitlines()[0]
    assert "Field" in header and "|" in header and "Value" in header


def test_summary_isolated_mode_subprocess() -> None:
    proc = subprocess.run(
        [sys.executable, "-I", str(_REPO_ROOT / "scripts" / "gear_shifting.py"), "--summary"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    lines = proc.stdout.splitlines()
    assert len(lines) == 1
    raw = lines[0]

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert len(raw.encode("utf-8")) < 2048
    assert data["mode"] == "resolve"


def test_help_isolated_mode_subprocess() -> None:
    proc = subprocess.run(
        [sys.executable, "-I", str(_REPO_ROOT / "scripts" / "gear_shifting.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
