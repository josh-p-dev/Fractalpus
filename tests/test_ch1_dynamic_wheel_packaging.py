"""Tests for CH-1 (#8386): dynamic wheel asset discovery, parity auditor, and depot>=0.8.0."""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

import tomllib

from fractalpus import _build_backend
from fractalpus.release_train.packaging_parity_auditor import (
    DEFAULT_ASSET_PREFIXES,
    audit_wheel_assets_parity,
    list_tracked_assets,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_simulated_wheel(wheel_path: Path, rel_paths: list[str]) -> None:
    """Create a minimal zip archive mimicking a wheel with fractalpus/_plugin_root/ entries."""
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in rel_paths:
            zf.writestr(f"fractalpus/_plugin_root/{rel}", b"payload")


def test_pyproject_drops_static_data_files_and_aligns_depot_extra() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    depot = data["project"]["optional-dependencies"]["depot"]
    assert depot == ["smartscript-depot>=0.8.0"]
    setuptools_cfg = data.get("tool", {}).get("setuptools", {})
    assert "data-files" not in setuptools_cfg


def test_build_backend_discovers_all_tracked_plugin_assets() -> None:
    expected = set(list_tracked_assets(REPO_ROOT, prefixes=DEFAULT_ASSET_PREFIXES))
    discovered = {rel for rel, _ in _build_backend._iter_plugin_files(REPO_ROOT)}
    missing = sorted(expected - discovered)
    assert not missing, f"_build_backend missed tracked assets: {missing}"
    assert any(p.startswith("smartscripts/packs/living_issue/") for p in discovered)
    assert any(p.startswith("smartscripts/packs/triad/") for p in discovered)


def test_parity_auditor_passes_on_complete_wheel_and_fails_on_omission(tmp_path: Path) -> None:
    tracked = list_tracked_assets(REPO_ROOT, prefixes=DEFAULT_ASSET_PREFIXES)
    assert tracked

    complete_whl = tmp_path / "fractalpus-0.0.0-py3-none-any.whl"
    _make_simulated_wheel(complete_whl, tracked)
    ok_report = audit_wheel_assets_parity(complete_whl, repo_root=REPO_ROOT)
    assert ok_report["ok"] is True
    assert ok_report["missing"] == []
    assert ok_report["expected_count"] == len(tracked)
    assert ok_report["present_count"] == len(tracked)

    omitted = next(
        p for p in tracked if p.startswith("smartscripts/packs/living_issue/")
    )
    incomplete_whl = tmp_path / "fractalpus-missing-py3-none-any.whl"
    _make_simulated_wheel(incomplete_whl, [p for p in tracked if p != omitted])
    fail_report = audit_wheel_assets_parity(incomplete_whl, repo_root=REPO_ROOT)
    assert fail_report["ok"] is False
    assert fail_report["missing"] == [omitted]

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.release_train.packaging_parity_auditor",
            "--wheel",
            str(incomplete_whl),
            "--repo-root",
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode != 0
    assert omitted in proc.stderr
