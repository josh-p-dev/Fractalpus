"""Receipt tests for SING-4A (#9734): unreachable fractalpus/crystallizer/** exorcism."""
from __future__ import annotations

import importlib
import pathlib
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DELETED_DIR = REPO_ROOT / "fractalpus" / "crystallizer"
DELETED_MODULES = (
    "fractalpus.crystallizer",
    "fractalpus.crystallizer.blood_transpiler",
    "fractalpus.crystallizer.differential_oracle",
    "fractalpus.crystallizer.mojo_transpiler",
    "fractalpus.crystallizer.pipeline",
    "fractalpus.crystallizer.shadow_promoter",
    "fractalpus.crystallizer.strangler_deleter",
    "fractalpus.crystallizer.wave_closeout_hook",
)


def test_crystallizer_directory_removed() -> None:
    assert not DELETED_DIR.exists()


@pytest.mark.parametrize("module_name", DELETED_MODULES)
def test_importing_deleted_module_raises_module_not_found(module_name: str) -> None:
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module_name)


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
