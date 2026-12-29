"""Tests for the zero legacy `cul` naming CI guard and CLI contracts."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_SCRIPT = REPO_ROOT / "scripts" / "ci_no_cul_guard.py"
CUL_RE = re.compile(r"\bcul\b", re.IGNORECASE)


def _run_python(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-B", *args],
        cwd=str(cwd or REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


def test_ci_no_cul_guard_passes_on_repo() -> None:
    proc = _run_python(str(GUARD_SCRIPT), "--repo-root", str(REPO_ROOT))
    assert proc.returncode == 0, f"Unexpected cul naming leaks:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        ("skills/example/SKILL.md", "Run the CUL helper now.\n"),
        ("docs/example.md", "Legacy cul documentation line.\n"),
        (
            "fractalpus/commands/example_cmd.py",
            'def register(subparsers):\n    subparsers.add_parser("ex", help="Run cul mode")\n',
        ),
    ],
)
def test_ci_no_cul_guard_fails_on_synthetic_leaks(
    tmp_path: Path, rel_path: str, content: str
) -> None:
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")

    proc = _run_python(str(GUARD_SCRIPT), "--repo-root", str(tmp_path))
    assert proc.returncode == 1, f"Expected exit 1, got {proc.returncode}: {proc.stdout}"
    assert rel_path in proc.stdout


def test_ci_no_cul_guard_ignores_internal_config_fallback(tmp_path: Path) -> None:
    cmd_file = tmp_path / "fractalpus" / "commands" / "cfg_cmd.py"
    cmd_file.parent.mkdir(parents=True, exist_ok=True)
    cmd_file.write_text(
        'def load_cfg(loaded):\n    return loaded.get("cul") or loaded.get("ghost_hands")\n',
        encoding="utf-8",
    )

    proc = _run_python(str(GUARD_SCRIPT), "--repo-root", str(tmp_path))
    assert proc.returncode == 0, f"False positive on internal fallback:\n{proc.stdout}"


@pytest.mark.parametrize(
    "cmd_args",
    [
        ("-m", "fractalpus", "hands", "status"),
        ("-m", "fractalpus", "ghost-hands", "status"),
        ("-m", "fractalpus", "--help"),
    ],
)
def test_cli_surfaces_have_zero_cul_mentions(cmd_args: tuple[str, ...]) -> None:
    proc = _run_python(*cmd_args)
    combined = f"{proc.stdout}\n{proc.stderr}"
    sanitized = (
        combined.replace(str(REPO_ROOT), "<REPO_ROOT>")
        .replace(str(REPO_ROOT).replace("\\", "/"), "<REPO_ROOT>")
        .replace("cul_cli.exe", "<LEGACY_CLI>")
        .replace("culd.exe", "<LEGACY_DAEMON>")
    )
    assert not CUL_RE.search(sanitized), f"Found `cul` in {' '.join(cmd_args)}:\n{sanitized}"


@pytest.mark.parametrize("switch_name", ["ghost_hands_kill_switch", "cul_kill_switch"])
def test_kill_switch_fails_closed(tmp_path: Path, switch_name: str) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / switch_name).write_text("halted\n", encoding="utf-8")

    # (a) status is a read-only probe reporting kill_switch_engaged: True
    status_proc = _run_python("-m", "fractalpus", "hands", "status", "--repo", str(tmp_path))
    assert status_proc.returncode == 0, (
        f"Expected exit code 0 for read-only status probe ({switch_name}), got {status_proc.returncode}:\n"
        f"stdout={status_proc.stdout}\nstderr={status_proc.stderr}"
    )
    assert "kill_switch_engaged" in status_proc.stdout and "True" in status_proc.stdout

    # (b) live actuation fails closed with exit code 2
    act_proc = _run_python(
        "-m", "fractalpus", "hands", "capture", "--hwnd", "owned-demo", "--repo", str(tmp_path)
    )
    assert act_proc.returncode == 2, (
        f"Expected exit code 2 for {switch_name}, got {act_proc.returncode}:\n"
        f"stdout={act_proc.stdout}\nstderr={act_proc.stderr}"
    )


def test_canonical_hands_formatter_in_hands_cmd() -> None:
    cli_source = (REPO_ROOT / "fractalpus" / "cli.py").read_text(encoding="utf-8")
    assert "def _format_hands_human" not in cli_source

    from fractalpus.commands.hands_cmd import _format_hands_human

    payload = {
        "tiers": ["isolated_hdesk", "watchable_os_desktop", "foreground_copilot"],
    }
    rendered = _format_hands_human("status", payload)
    assert "Watchable Virtual Desktops 2..N: available" in rendered
