"""Standalone unit tests for `rsi_recursion_experiment --summary` output mode."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from benchmarks.rsi import rsi_recursion_experiment


def test_summary_text_offline_single_line(capsys: pytest.CaptureFixture[str]) -> None:
    rc = rsi_recursion_experiment.main(["--offline", "--summary"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    line = lines[0]
    assert "ok=True" in line
    assert "offline_passed=True" in line
    assert "checks_passed=" in line
    assert "checks_total=" in line
    assert "live_agents_executed=False" in line
    assert "sections=offline_contract" in line


def test_summary_json_compact_sorted(capsys: pytest.CaptureFixture[str]) -> None:
    rc = rsi_recursion_experiment.main(["--offline", "--summary", "--json"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]
    assert " " not in raw

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert data["ok"] is True
    assert data["offline_passed"] is True
    assert data["checks_total"] > 0
    assert data["checks_passed"] == data["checks_total"]
    assert data["live_agents_executed"] is False
    assert data["sections"] == "offline_contract"


def test_summary_empty_result(capsys: pytest.CaptureFixture[str]) -> None:
    rc = rsi_recursion_experiment.main(["--summary"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert lines[0] == "sections=none"


def test_summary_run_recursion(capsys: pytest.CaptureFixture[str]) -> None:
    rc = rsi_recursion_experiment.main(
        ["--run-recursion", "--replicates", "1", "--summary", "--json"]
    )
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]
    assert " " not in raw
    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert data["sections"] == "run_recursion"
    assert data["recursion_tasks"] > 0


def test_default_and_json_backward_compatible(capsys: pytest.CaptureFixture[str]) -> None:
    rc_default = rsi_recursion_experiment.main(["--offline"])
    out_default = capsys.readouterr().out
    assert rc_default == 0
    assert len(out_default.splitlines()) == 1
    payload_default = json.loads(out_default)
    assert payload_default["ok"] is True
    assert "offline_contract" in payload_default

    rc_json = rsi_recursion_experiment.main(["--offline", "--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    assert len(out_json.splitlines()) > 1
    payload_json = json.loads(out_json)
    assert payload_json["ok"] is True
    assert "offline_contract" in payload_json
