"""Behavioral parity tests for ZZ-1 #7917: native CLI flag parity & board delegation hint."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BLOOD_LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"


def _locate_blood() -> str | None:
    proc = subprocess.run(
        [sys.executable, "-B", str(BLOOD_LOCATOR), "--tool", "blood"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    path = proc.stdout.strip()
    return path if path and Path(path).exists() else None


def test_blood_cli_board_delegate_hint_contract() -> None:
    blood = _locate_blood()
    if blood is None:
        pytest.skip("blood toolchain not installed")

    iso_db = REPO_ROOT / ".ops" / "tmp" / "blood_zz1_cli_db"
    iso_db.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [blood, "--db", str(iso_db), "test", "-k", "board"],
        cwd=REPO_ROOT / "fractalpus-native" / "cli",
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"blood cli board tests failed:\n{proc.stdout}\n{proc.stderr}"


def test_blood_bus_comms_no_worktree_cleanup_contract() -> None:
    blood = _locate_blood()
    if blood is None:
        pytest.skip("blood toolchain not installed")

    iso_db = REPO_ROOT / ".ops" / "tmp" / "blood_zz1_bus_db"
    iso_db.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [blood, "--db", str(iso_db), "test", "-k", "no-worktree-cleanup"],
        cwd=REPO_ROOT / "fractalpus-native" / "bus_comms",
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"blood bus_comms no-worktree-cleanup tests failed:\n{proc.stdout}\n{proc.stderr}"
