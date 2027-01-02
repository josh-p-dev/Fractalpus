"""Receipt tests for RSI-3C (#9673): dead crystallizer_closeout_cell exorcism."""
from __future__ import annotations

import importlib
import pathlib
import subprocess
import sys

import pytest

from fractalpus.bus_cells import discover_cell_names

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DELETED_CELL = REPO_ROOT / "fractalpus" / "bus_cells" / "crystallizer_closeout_cell.py"


def test_dead_cell_file_removed() -> None:
    assert not DELETED_CELL.exists()


def test_discover_cell_names_excludes_dead_cell() -> None:
    names = discover_cell_names()
    assert "crystallizer_closeout_cell" not in names
    assert names


def test_importing_dead_cell_raises_module_not_found() -> None:
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("fractalpus.bus_cells.crystallizer_closeout_cell")


def test_reachability_gate_passes() -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "reachability_gate.py")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PASS" in proc.stdout
