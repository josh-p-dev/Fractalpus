"""Standalone unit tests for `north_star_cul_demo --summary` output mode."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEMO_PATH = _REPO_ROOT / "benchmarks" / "cul" / "north_star_cul_demo.py"


def _load_demo_module():
    spec = importlib.util.spec_from_file_location("north_star_cul_demo", _DEMO_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


north_star_cul_demo = _load_demo_module()


def test_old_script_removed() -> None:
    assert not (_REPO_ROOT / "scripts" / "north_star_cul_demo.py").exists()
    assert _DEMO_PATH.is_file()


def test_summary_text_single_line(capsys: pytest.CaptureFixture[str]) -> None:
    rc = north_star_cul_demo.main(["--summary"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    line = lines[0]
    for key in (
        "all_invariants_passed=",
        "b901_effects=",
        "b902_effects=",
        "duplicate_effects=",
        "event_count=",
        "gate_passed=",
        "run_id=",
        "source=",
        "wrong_effects=",
    ):
        assert key in line


def test_summary_json_compact_sorted(capsys: pytest.CaptureFixture[str]) -> None:
    rc = north_star_cul_demo.main(["--summary", "--json"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]
    assert " " not in raw

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert set(data.keys()) == {
        "all_invariants_passed",
        "b901_effects",
        "b902_effects",
        "duplicate_effects",
        "event_count",
        "gate_passed",
        "run_id",
        "source",
        "wrong_effects",
    }
    assert data["all_invariants_passed"] is True
    assert data["gate_passed"] is True
    assert data["run_id"] == "north_star_w11"
    assert data["source"] == "sim"


def test_summary_custom_run_id_and_failure_flag(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = north_star_cul_demo.main(
        ["--run-id", "custom_run_1", "--bypass-rebind-guard", "--summary", "--json"]
    )
    captured = capsys.readouterr()

    assert rc == 1
    lines = captured.out.splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["run_id"] == "custom_run_1"
    assert data["all_invariants_passed"] is False
    assert data["wrong_effects"] >= 1


def test_summary_pr_gate_demo_text_and_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_txt = north_star_cul_demo.main(["--pr-gate-demo", "--summary"])
    out_txt = capsys.readouterr().out
    assert rc_txt == 0
    txt_lines = out_txt.splitlines()
    assert len(txt_lines) == 1
    assert "mode=pr_gate_demo" in txt_lines[0]
    assert "passed=True" in txt_lines[0]

    rc_json = north_star_cul_demo.main(["--pr-gate-demo", "--summary", "--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    json_lines = out_json.splitlines()
    assert len(json_lines) == 1
    raw = json_lines[0]
    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert set(data.keys()) == {
        "broken_xml_failed",
        "clean_verdict",
        "mode",
        "passed",
        "zero_viewbox_failed",
    }
    assert data["mode"] == "pr_gate_demo"
    assert data["passed"] is True


def test_default_and_json_backward_compatible(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_default = north_star_cul_demo.main([])
    out_default = capsys.readouterr().out
    assert rc_default == 0
    assert "north_star_cul_demo: PASS (run_id=north_star_w11)" in out_default

    rc_json = north_star_cul_demo.main(["--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    data = json.loads(out_json)
    assert "schema_version" in data
    assert "trace_ndjson" in data
    assert "negative_controls" in data
