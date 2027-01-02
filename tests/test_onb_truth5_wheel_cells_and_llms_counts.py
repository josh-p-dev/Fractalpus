"""Tests for Issue #9951 (ONB-TRUTH-5): wheel *_cells packaging and llms.txt counts."""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import re
import sys
import zipfile
from pathlib import Path

import pytest

from fractalpus.docs_sync.s0_facts import _collect_capability_index

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_pyproject_packages_find() -> dict[str, object]:
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib  # type: ignore[import-not-found]
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return dict(data["tool"]["setuptools"]["packages"]["find"])


def test_all_fractalpus_subpackages_including_cells_discovered() -> None:
    cfg = _load_pyproject_packages_find()
    assert cfg.get("namespaces") is True
    include_patterns = [str(p) for p in cfg.get("include", ["*"])]
    exclude_patterns = [str(p) for p in cfg.get("exclude", [])]

    init_packages = sorted(
        p.parent.relative_to(REPO_ROOT).as_posix().replace("/", ".")
        for p in (REPO_ROOT / "fractalpus").rglob("__init__.py")
        if "__pycache__" not in p.parts and "_plugin_root" not in p.parts
    )
    assert init_packages, "Expected fractalpus subpackages with __init__.py"
    assert "fractalpus.capability_discovery_cells" in init_packages

    def _matches_cfg(pkg: str) -> bool:
        included = any(fnmatch.fnmatch(pkg, pat) for pat in include_patterns)
        excluded = any(fnmatch.fnmatch(pkg, pat) for pat in exclude_patterns)
        return included and not excluded

    missing = [pkg for pkg in init_packages if not _matches_cfg(pkg)]
    assert missing == [], f"Subpackages missing from pyproject patterns: {missing}"

    cell_packages = [pkg for pkg in init_packages if "_cells" in pkg]
    assert "fractalpus.capability_discovery_cells" in cell_packages
    missing_cells = [pkg for pkg in cell_packages if not _matches_cfg(pkg)]
    assert missing_cells == [], (
        f"*_cells packages missing from discovery: {missing_cells}"
    )

    if importlib.util.find_spec("setuptools") is not None:
        from setuptools import find_namespace_packages

        discovered = set(
            find_namespace_packages(
                where=str(REPO_ROOT / str(cfg.get("where", ["."])[0])),
                include=include_patterns,
                exclude=exclude_patterns,
            )
        )
        missing_setuptools = [pkg for pkg in init_packages if pkg not in discovered]
        assert missing_setuptools == [], (
            f"Subpackages missing from setuptools discovery: {missing_setuptools}"
        )


def test_build_backend_wheel_includes_all_subpackages_and_cells(tmp_path: Path) -> None:
    from fractalpus import _build_backend

    pkg_files = dict(_build_backend._iter_package_py_files(REPO_ROOT))
    assert "fractalpus/capability_discovery_cells/__init__.py" in pkg_files
    assert "fractalpus/capability_discovery_cells/action_index.py" in pkg_files

    init_files = sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in (REPO_ROOT / "fractalpus").rglob("__init__.py")
        if "__pycache__" not in p.parts and "_plugin_root" not in p.parts
    )
    missing_in_iter = [rel for rel in init_files if rel not in pkg_files]
    assert missing_in_iter == [], (
        f"Subpackage __init__.py missing from _iter_package_py_files: {missing_in_iter}"
    )

    pytest.importorskip("setuptools")
    whl_name = _build_backend.build_wheel(str(tmp_path))
    whl_path = tmp_path / whl_name
    assert whl_path.is_file()

    with zipfile.ZipFile(whl_path, "r") as zf:
        names = set(zf.namelist())

    missing_in_wheel = [rel for rel in pkg_files if rel not in names]
    assert missing_in_wheel == [], (
        f"Python modules missing from wheel: {missing_in_wheel}"
    )
    assert "fractalpus/capability_discovery_cells/action_index.py" in names


def test_collect_capability_index_matches_tracked_sources_and_llms() -> None:
    cap_idx = _collect_capability_index(REPO_ROOT)

    assert cap_idx["smartscripts_count"] > 0
    assert cap_idx["enabled_capabilities_count"] > 0

    expected_bundled_ss = sum(
        1
        for p in (REPO_ROOT / "smartscripts").rglob("*.smartscript.json")
        if p.is_file()
    )
    assert expected_bundled_ss > 0
    assert cap_idx["smartscripts_count"] == expected_bundled_ss

    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    expected_enabled = sum(
        1
        for key, val in cfg.items()
        if key not in ("capabilities", "features")
        and (
            (isinstance(val, bool) and val)
            or (isinstance(val, dict) and val.get("enabled") is True)
        )
    )
    assert expected_enabled > 0
    assert cap_idx["enabled_capabilities_count"] == expected_enabled

    llms_text = (REPO_ROOT / "llms.txt").read_text(encoding="utf-8")
    match = re.search(
        r"`smartscripts_count=(\d+)`,\s*`enabled_capabilities_count=(\d+)`",
        llms_text,
    )
    assert match is not None, "llms.txt missing capability index summary line"
    assert int(match.group(1)) == cap_idx["smartscripts_count"]
    assert int(match.group(2)) == cap_idx["enabled_capabilities_count"]
