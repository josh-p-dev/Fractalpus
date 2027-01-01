"""Behavioral tests for WW-3 Anti-Flattening Gate, Role Exorcism & Razor-Thin L0 Gate."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.rsi.wave_scorecard import (
    _compute_zero_dollar_smartscript_kpi,
    format_scorecard_banner,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "anti_smartscript_flattening_gate.py"


def _run_gate(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(GATE_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_role_files_pass_anti_flattening_gate() -> None:
    proc = _run_gate("--root", str(REPO_ROOT), "--strict", "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["violation_count"] == 0


def test_wave_scorecard_3gear_and_backward_compat_keys() -> None:
    kpi = _compute_zero_dollar_smartscript_kpi(
        [
            {"execution_mode": "native_blood", "success": True, "non_noop": True},
            {"execution_mode": "llm", "success": True, "non_noop": True},
        ]
    )
    assert kpi["three_gear_smartscript_share"] == 0.5
    assert kpi["three_gear_ops_count"] == 1
    assert kpi["zero_dollar_smartscript_share"] == 0.5
    assert kpi["zero_dollar_ops_count"] == 1
    assert kpi["total_mechanical_ops_count"] == 2

    banner = format_scorecard_banner({"wave_id": "ww3", **kpi})
    assert "3g_share=50%" in banner
    assert "$0_share=" not in banner


def test_gate_flags_flattening_with_file_and_line(tmp_path: Path) -> None:
    roles_dir = tmp_path / "pcp" / "roles"
    roles_dir.mkdir(parents=True)
    bad = roles_dir / "sample.md"
    bad.write_text("# Sample\nUse a " + "$" + "0 SmartScript here.\n", encoding="utf-8")

    proc = _run_gate("--root", str(tmp_path), "--strict", "--json")
    assert proc.returncode != 0
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["violation_count"] == 1
    assert data["violations"][0]["file"] == "pcp/roles/sample.md"
    assert data["violations"][0]["line"] == 2


def test_l0_shell_ops_redirect_gate() -> None:
    bad_cmd = "git status; gh pr list --state open; pytest -q"
    proc = _run_gate("--check-l0-shell", bad_cmd, "--json")
    assert proc.returncode != 0
    data = json.loads(proc.stdout)
    assert data["redirect_required"] is True
    assert "chief_of_staff" in data["redirect_targets"]
    assert "depot://meta/do" in data["redirect_targets"]
    assert "depot://meta/smartscript-composer" in data["redirect_targets"]

    ok_proc = _run_gate("--check-l0-shell", "git status", "--json")
    assert ok_proc.returncode == 0
    ok_data = json.loads(ok_proc.stdout)
    assert ok_data["redirect_required"] is False
