"""End-to-end Python/Blood flag parity tests for ``bus_comms`` CLI flags.

Issue #6826 (Epic #6822):
Verifies parity between Python CLI parsers and the native Blood ``bus_comms``
verb handlers for:
- ``retire --no-worktree-cleanup`` (UL-1 / #6824)
- ``launch-one --auto-role-layer`` (UL-2 / #6825)
  (and ``launch`` / ``launch-sniper`` Python registrations sharing the flag)

Live Blood binary invocations run when the compiled ``bus_comms`` binary is
available on disk; otherwise those live tests skip with an explicit reason
while Python CLI and Blood source-contract parity checks still execute.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

from fractalpus.bus.launch_cells.cli import register_launch_commands
from fractalpus.bus.retire_cells.cli_register import register_retire_commands

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_BUS_COMMS_DIR = _REPO_ROOT / "fractalpus-native" / "bus_comms"
_RETIRE_BLOOD = _BUS_COMMS_DIR / "lifecycle_rebind_retire.blood"
_LAUNCH_BLOOD = _BUS_COMMS_DIR / "lifecycle_launch.blood"


def _build_bus_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus bus")
    subparsers = parser.add_subparsers(dest="command")
    register_retire_commands(subparsers)
    register_launch_commands(subparsers)
    return parser


def _find_blood_bus_comms_bin() -> pathlib.Path | None:
    """Locate a compiled native Blood ``bus_comms`` binary if present."""
    env_bin = os.environ.get("FRACTALPUS_BUS_COMMS_BIN", "").strip()
    if env_bin:
        candidate = pathlib.Path(env_bin)
        if candidate.is_file():
            return candidate

    exe_name = "bus_comms.exe" if sys.platform == "win32" else "bus_comms"
    candidates = [
        _REPO_ROOT / "fractalpus-native" / "target" / "release" / exe_name,
        _REPO_ROOT / "fractalpus-native" / "target" / "debug" / exe_name,
        _BUS_COMMS_DIR / "target" / "release" / exe_name,
        _BUS_COMMS_DIR / "target" / "debug" / exe_name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    on_path = shutil.which(exe_name) or shutil.which("bus_comms")
    return pathlib.Path(on_path) if on_path else None


# ---------------------------------------------------------------------------
# Python CLI flag registration & subprocess acceptance parity
# ---------------------------------------------------------------------------


def test_python_retire_parser_exposes_no_worktree_cleanup() -> None:
    parser = _build_bus_parser()

    default_args = parser.parse_args(["retire", "--cid", "cid-default"])
    assert default_args.no_worktree_cleanup is False

    flagged_args = parser.parse_args(
        ["retire", "--cid", "cid-skip", "--no-worktree-cleanup"]
    )
    assert flagged_args.no_worktree_cleanup is True


def test_python_launch_parsers_expose_auto_role_layer() -> None:
    parser = _build_bus_parser()

    cases = (
        ["launch-one", "--level", "L3", "--role", "builder"],
        ["launch", "--manifest", "manifest.json"],
        [
            "launch-sniper",
            "--slot",
            "sniper-1",
            "--title",
            "Sniper",
            "--brief-file",
            "brief.md",
            "--sniper-file",
            "target.py",
        ],
    )
    for argv in cases:
        default_args = parser.parse_args(argv)
        assert default_args.auto_role_layer is False

        flagged_args = parser.parse_args([*argv, "--auto-role-layer"])
        assert flagged_args.auto_role_layer is True


def test_python_cli_subprocess_retire_no_worktree_cleanup_dry_run() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "bus",
            "retire",
            "--dry-run",
            "--no-worktree-cleanup",
            "--cid",
            "cid-parity-6826",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert "InvalidInput" not in proc.stderr
    assert "InvalidInput" not in proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["conversation_id"] == "cid-parity-6826"
    assert payload["dry_run"] is True


def test_python_cli_subprocess_launch_one_help_advertises_auto_role_layer() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "bus",
            "launch-one",
            "--help",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert "--auto-role-layer" in proc.stdout


# ---------------------------------------------------------------------------
# Blood verb source contract parity (always runs, even without Blood binary)
# ---------------------------------------------------------------------------


def test_blood_verb_retire_handles_no_worktree_cleanup_flag() -> None:
    source = _RETIRE_BLOOD.read_text(encoding="utf-8")
    assert 'a == "--no-worktree-cleanup"' in source
    assert "worktree_cleanup = false" in source


def test_blood_launch_parser_handles_auto_role_layer_flag() -> None:
    source = _LAUNCH_BLOOD.read_text(encoding="utf-8")
    assert 'a == "--auto-role-layer"' in source
    assert "auto_role_layer = true" in source


# ---------------------------------------------------------------------------
# Live Blood binary parity (executes when compiled binary is available)
# ---------------------------------------------------------------------------


def test_blood_binary_retire_accepts_no_worktree_cleanup_dry_run(
    tmp_path: pathlib.Path,
) -> None:
    bin_path = _find_blood_bus_comms_bin()
    if bin_path is None:
        pytest.skip("compiled Blood bus_comms binary not present in this environment")

    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            str(bin_path),
            "retire",
            "--dry-run",
            "--no-worktree-cleanup",
            "--no-reap-orphans",
            "--cid",
            "cid-blood-parity-6826",
            "--repo-root",
            str(tmp_path),
            "--shifts-dir",
            str(shifts_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert "unknown or incomplete flag" not in proc.stderr
    assert "unknown or incomplete flag" not in proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload.get("dry_run") is True


def test_blood_binary_launch_one_accepts_auto_role_layer_flag() -> None:
    bin_path = _find_blood_bus_comms_bin()
    if bin_path is None:
        pytest.skip("compiled Blood bus_comms binary not present in this environment")

    # Pass --auto-role-layer without required brief/endpoint so the CLI validates
    # flags and exits cleanly without side effects or rejecting the flag itself.
    proc = subprocess.run(
        [
            str(bin_path),
            "launch-one",
            "--level",
            "L3",
            "--role",
            "builder",
            "--auto-role-layer",
            "--brief-file",
            str(_REPO_ROOT / ".nonexistent-brief-6826.md"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30.0,
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert "unknown or unsupported flag" not in combined
    assert "--auto-role-layer" not in combined
