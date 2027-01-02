"""Behavioral tests for BH-5A (#9472) AST live-reachability hard-gate."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "reachability_gate.py"


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _run_gate(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(GATE_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_diff_aware_flags_unwired_new_module(tmp_path: Path) -> None:
    _write(tmp_path / "fractalpus" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "cli.py",
        "def main():\n    return 0\n",
    )
    _write(
        tmp_path / "fractalpus" / "orphan_mod.py",
        "def unused():\n    return 42\n",
    )

    proc = _run_gate(
        "--repo-root",
        str(tmp_path),
        "--changed-files",
        "fractalpus/orphan_mod.py",
        "--json",
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["mode"] == "diff"
    assert "fractalpus/orphan_mod.py" in payload["unwired_new_modules"]
    assert any(v["kind"] == "unwired_module" for v in payload["violations"])


def test_wired_module_via_command_spec_passes(tmp_path: Path) -> None:
    _write(tmp_path / "fractalpus" / "__init__.py", "")
    _write(tmp_path / "fractalpus" / "commands" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "commands" / "hello_cmd.py",
        "from fractalpus.helpers import greet\nCOMMAND_SPEC = object()\n",
    )
    _write(
        tmp_path / "fractalpus" / "helpers.py",
        "def greet():\n    return 'hi'\n",
    )

    proc = _run_gate(
        "--repo-root",
        str(tmp_path),
        "--changed-files",
        "fractalpus/helpers.py",
        "--json",
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["unwired_new_modules"] == []


def test_diff_aware_flags_new_wiring_exempt_marker(tmp_path: Path) -> None:
    _write(tmp_path / "fractalpus" / "__init__.py", "")
    _write(
        tmp_path / "fractalpus" / "cli.py",
        "from fractalpus import exempt_mod\n",
    )
    _write(
        tmp_path / "fractalpus" / "exempt_mod.py",
        "# wiring-exempt: test\nVALUE = 1\n",
    )

    proc = _run_gate(
        "--repo-root",
        str(tmp_path),
        "--changed-files",
        "fractalpus/exempt_mod.py",
        "--json",
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert "fractalpus/exempt_mod.py" in payload["new_wiring_exempt_violations"]
    assert any(v["kind"] == "new_wiring_exempt" for v in payload["violations"])


def test_command_spec_auto_discovery_and_cli_invocation() -> None:
    from fractalpus.commands import discover_commands

    specs = discover_commands()
    assert "reachability" in specs
    spec = specs["reachability"]
    assert spec.group == "quality"

    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "reachability", "--full-repo", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["mode"] == "full-repo"
    assert payload["total_modules"] > 0


def test_live_repo_performance_under_2s() -> None:
    proc = _run_gate("--repo-root", str(REPO_ROOT), "--full-repo", "--json")
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["mode"] == "full-repo"
    assert payload["elapsed_ms"] < 2000, f"Too slow: {payload['elapsed_ms']}ms"
    assert payload["entrypoints_count"] > 0
    assert payload["reachable_count"] > 0
