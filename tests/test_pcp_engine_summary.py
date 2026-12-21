"""Standalone tests for scripts/pcp_engine.py --summary compact output flag."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "pcp_engine.py"


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _setup_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".ops" / "pcp").mkdir(parents=True)
    (repo / ".ops" / "MISSION.json").write_text(
        json.dumps({"status": "active", "scope_repo": ".", "revision": 1, "superseded_by": None}),
        encoding="utf-8",
    )
    (repo / ".ops" / "CURRENT.md").write_text("# Live Board\nOK.", encoding="utf-8")
    return repo


def test_init_and_pin_summary(tmp_path: Path) -> None:
    """init --summary and pin --summary emit single compact lines."""
    repo = _setup_repo(tmp_path)
    p_init = _run_cli(
        "init",
        "--level",
        "L3",
        "--role",
        "builder",
        "--slot",
        "w60a_test",
        "--conversation-id",
        "conv-w60a-1",
        "--cwd",
        str(repo),
        "--pin",
        "initial pin",
        "--summary",
    )
    assert p_init.returncode == 0, p_init.stderr
    lines = [ln for ln in p_init.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1
    assert "[pcp_engine] cmd=init" in lines[0]
    assert "level=L3" in lines[0]
    assert "role=builder" in lines[0]
    assert "slot=w60a_test" in lines[0]
    assert "pins=1" in lines[0]

    p_pin = _run_cli(
        "pin",
        "second pin",
        "--conversation-id",
        "conv-w60a-1",
        "--cwd",
        str(repo),
        "--summary",
    )
    assert p_pin.returncode == 0, p_pin.stderr
    pin_lines = [ln for ln in p_pin.stdout.splitlines() if ln.strip()]
    assert len(pin_lines) == 1
    assert "[pcp_engine] cmd=pin" in pin_lines[0]
    assert "pins=2" in pin_lines[0]


def test_render_summary_text_and_json(tmp_path: Path) -> None:
    """render --summary emits a single compact line in both text and json modes."""
    repo = _setup_repo(tmp_path)
    p_text = _run_cli(
        "render",
        "--level",
        "L2",
        "--role",
        "verifier",
        "--slot",
        "w60a_r",
        "--cwd",
        str(repo),
        "--summary",
    )
    assert p_text.returncode == 0, p_text.stderr
    lines = [ln for ln in p_text.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1
    assert "[pcp_engine] cmd=render" in lines[0]
    assert "level=L2" in lines[0]
    assert "role=verifier" in lines[0]
    assert "chars=" in lines[0]
    assert "tokens=" in lines[0]
    assert "layers=" in lines[0]

    p_json = _run_cli(
        "render",
        "--format",
        "json",
        "--level",
        "L2",
        "--role",
        "verifier",
        "--slot",
        "w60a_r",
        "--cwd",
        str(repo),
        "--summary",
    )
    assert p_json.returncode == 0, p_json.stderr
    jlines = [ln for ln in p_json.stdout.splitlines() if ln.strip()]
    assert len(jlines) == 1
    data = json.loads(jlines[0])
    assert data["cmd"] == "render"
    assert data["level"] == "L2"
    assert data["role"] == "verifier"
    assert "text" not in data
    assert "layers_loaded" not in data
    assert isinstance(data["chars"], int)
    assert isinstance(data["layers_count"], int)


def test_inspect_summary_and_default_compat(tmp_path: Path) -> None:
    """inspect --summary emits a single line; default inspect/render remain unchanged."""
    repo = _setup_repo(tmp_path)
    p_sum = _run_cli("inspect", "--cwd", str(repo), "--summary")
    assert p_sum.returncode == 0, p_sum.stderr
    lines = [ln for ln in p_sum.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1
    assert "[pcp_engine] cmd=inspect" in lines[0]
    assert "chars=" in lines[0]
    assert "tokens=" in lines[0]

    p_full = _run_cli("inspect", "--cwd", str(repo))
    assert p_full.returncode == 0, p_full.stderr
    assert "\n" in p_full.stdout.strip()
    full_data = json.loads(p_full.stdout)
    assert "layers_loaded" in full_data
    assert "custom_pins" in full_data
    assert "plugin_root" in full_data
