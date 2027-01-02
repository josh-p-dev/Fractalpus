"""Regression tests for SING-4B (#9735): tablets_federated exorcism."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

DELETED_MODULES = (
    "fractalpus.tablets_federated.__main__",
    "fractalpus.tablets_federated.capsule_runner",
    "fractalpus.tablets_federated.curated_packs",
    "fractalpus.tablets_federated.federation_bridge",
    "fractalpus.tablets_federated.genius_capsule",
    "fractalpus.tablets_federated.signing",
)

SURVIVOR_MODULES = (
    "fractalpus.tablets_federated.schema",
    "fractalpus.tablets_federated.scrubber",
    "fractalpus",
    "fractalpus.cli",
    "fractalpus.epistemic",
    "fractalpus.capsules.genius_capsule_v1",
    "fractalpus.federation_meld.meld_five_outcome_sync",
    "fractalpus.pilots.handoff_capsule.packager",
    "fractalpus.projects.mailbox",
    "fractalpus.bus_cells.federated_tablet_and_qa_cell",
)


def test_only_survivor_modules_remain_on_disk() -> None:
    pkg_dir = REPO_ROOT / "fractalpus" / "tablets_federated"
    remaining = sorted(p.name for p in pkg_dir.glob("*.py"))
    assert remaining == ["__init__.py", "schema.py", "scrubber.py"]
    assert not (REPO_ROOT / "tests" / "test_tablets_federated_scrubber_signing_edges.py").exists()
    assert not (REPO_ROOT / "tests" / "test_cw3_federated_genius_capsule_transplant.py").exists()


@pytest.mark.parametrize("mod_name", DELETED_MODULES)
def test_deleted_modules_raise_module_not_found(mod_name: str) -> None:
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(mod_name)


@pytest.mark.parametrize("mod_name", SURVIVOR_MODULES)
def test_survivor_and_caller_modules_import_cleanly(mod_name: str) -> None:
    mod = importlib.import_module(mod_name)
    assert mod is not None


def test_no_wiring_exempt_in_tablets_federated() -> None:
    pkg_dir = REPO_ROOT / "fractalpus" / "tablets_federated"
    for py_file in sorted(pkg_dir.glob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        assert "wiring-exempt" not in text, f"Found wiring-exempt in {py_file.name}"
