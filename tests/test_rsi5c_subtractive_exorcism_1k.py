"""Regression test for RSI-5C (#9696): subtractive Stage-A dead-code exorcism."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

DELETED_LEGACY_STAGE_A_FILES = (
    "scripts/run_ghost_hands_stage_a_proof.py",
    "scripts/ghost_hands_stage_a_telemetry.py",
    "tests/test_gh_stage_a_unseen_app_proof.py",
    "tests/test_gh_stage_a_superlinear_telemetry_mosaic.py",
)

CORE_PACKAGES = (
    "fractalpus",
    "fractalpus.cli",
    "fractalpus.bus",
    "fractalpus.routing",
    "fractalpus.epistemic",
)


@pytest.mark.parametrize("rel_path", DELETED_LEGACY_STAGE_A_FILES)
def test_deleted_legacy_stage_a_files_absent(rel_path: str) -> None:
    target = REPO_ROOT / rel_path
    assert not target.exists(), f"Legacy Stage-A file should be deleted: {rel_path}"


@pytest.mark.parametrize("module_name", CORE_PACKAGES)
def test_core_packages_import_cleanly(module_name: str) -> None:
    mod = importlib.import_module(module_name)
    assert mod is not None
