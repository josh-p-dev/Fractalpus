"""Tests for PEP-420 wheel subpackage discovery parity gate (#8322)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from setuptools import find_packages

from scripts.check_wheel_packaging import check_wheel_packaging

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_wheel_packaging.py"

PREVIOUSLY_DROPPED_SUBPACKAGES = (
    "fractalpus.board",
    "fractalpus.quality",
    "fractalpus.quality.downstream_crucible",
    "fractalpus.pilots",
    "fractalpus.pilots.distill_mind",
    "fractalpus.pilots.handoff_capsule",
    "fractalpus.pilots.reopen_ideas",
    "fractalpus.pilots.specialize",
    "fractalpus.pilots.truth_check",
    "fractalpus.pilots.unhollow",
    "fractalpus.benchmarks",
    "fractalpus.oracle_cells",
)


def test_live_repo_parity_direct() -> None:
    report = check_wheel_packaging(REPO_ROOT)
    assert report["ok"] is True
    assert report["missing_packages"] == []


def test_live_repo_parity_cli_json() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--repo-root", str(REPO_ROOT), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["missing_packages"] == []


def test_previously_dropped_subpackages_are_discovered() -> None:
    found = set(
        find_packages(
            where=str(REPO_ROOT),
            include=["fractalpus*"],
            exclude=["benchmarks*", "tests*"],
        )
    )
    missing = [pkg for pkg in PREVIOUSLY_DROPPED_SUBPACKAGES if pkg not in found]
    assert missing == [], f"Expected subpackages missing from find_packages: {missing}"


def test_adversarial_orphan_package_detected(tmp_path: Path) -> None:
    (tmp_path / "fractalpus").mkdir()
    (tmp_path / "fractalpus" / "__init__.py").write_text('"""Root."""\n', encoding="utf-8")

    good_pkg = tmp_path / "fractalpus" / "good_pkg"
    good_pkg.mkdir()
    (good_pkg / "__init__.py").write_text('"""Good."""\n', encoding="utf-8")
    (good_pkg / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")

    orphan_pkg = tmp_path / "fractalpus" / "orphan_pkg"
    orphan_pkg.mkdir()
    (orphan_pkg / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")

    report = check_wheel_packaging(tmp_path)
    assert report["ok"] is False
    assert report["missing_packages"] == ["fractalpus.orphan_pkg"]

    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--repo-root", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert "fractalpus.orphan_pkg" in payload["missing_packages"]


def test_nested_orphan_parent_caught(tmp_path: Path) -> None:
    (tmp_path / "fractalpus").mkdir()
    (tmp_path / "fractalpus" / "__init__.py").write_text('"""Root."""\n', encoding="utf-8")

    child = tmp_path / "fractalpus" / "orphan_parent" / "child"
    child.mkdir(parents=True)
    (child / "__init__.py").write_text('"""Child."""\n', encoding="utf-8")
    (child / "mod.py").write_text("VALUE = 3\n", encoding="utf-8")

    report = check_wheel_packaging(tmp_path)
    assert report["ok"] is False
    assert "fractalpus.orphan_parent.child" in report["missing_packages"]
