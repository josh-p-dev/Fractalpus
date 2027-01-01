"""Behavioral regression tests for ZZ-2 clean-room wheel packaging & import parity."""

from __future__ import annotations

import importlib.util
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "wheel_smoke_gate.py"
_MODULE_NAME = "_zz2_wheel_smoke_gate_under_test"

ZZ2_REQUIRED_MODULES: tuple[str, ...] = (
    "fractalpus._paths",
    "fractalpus.memory_rollup",
    "fractalpus.world_fabric",
    "fractalpus.hud",
    "fractalpus.crucibles",
)


def _load_gate() -> ModuleType:
    existing = sys.modules.get(_MODULE_NAME)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def gate() -> ModuleType:
    return _load_gate()


def test_critical_imports_include_zz2_modules(gate: ModuleType) -> None:
    critical = set(gate.CRITICAL_IMPORTS)
    for mod in ZZ2_REQUIRED_MODULES:
        assert mod in critical, f"Missing ZZ-2 module in CRITICAL_IMPORTS: {mod}"


def test_validate_import_origin_rejects_repo_and_staged_src(
    gate: ModuleType, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    staged_src = tmp_path / "staged"
    site_packages = tmp_path / "venv" / "site-packages"

    repo_mod = repo_root / "fractalpus" / "hud" / "__init__.py"
    staged_mod = staged_src / "fractalpus" / "hud" / "__init__.py"
    site_mod = site_packages / "fractalpus" / "hud" / "__init__.py"

    for p in (repo_mod, staged_mod, site_mod):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("", encoding="utf-8")

    res_repo = gate.validate_import_origin(
        "fractalpus.hud",
        str(repo_mod),
        site_packages_dirs=[site_packages, repo_root],
        repo_root=repo_root,
        staged_src=staged_src,
    )
    assert res_repo["ok"] is False
    assert res_repo["in_repo_root"] is True

    res_staged = gate.validate_import_origin(
        "fractalpus.hud",
        str(staged_mod),
        site_packages_dirs=[site_packages, staged_src],
        repo_root=repo_root,
        staged_src=staged_src,
    )
    assert res_staged["ok"] is False
    assert res_staged["in_staged_src"] is True

    res_site = gate.validate_import_origin(
        "fractalpus.hud",
        str(site_mod),
        site_packages_dirs=[site_packages],
        repo_root=repo_root,
        staged_src=staged_src,
    )
    assert res_site["ok"] is True
    assert res_site["in_site_packages"] is True
    assert res_site["in_repo_root"] is False
    assert res_site["in_staged_src"] is False


def test_detect_scripts_leakage(gate: ModuleType) -> None:
    clean = gate.detect_scripts_leakage(["fractalpus", "fractalpus.hud", "my_scripts"])
    assert clean["ok"] is True
    assert clean["leaked_modules"] == []
    assert clean["error"] is None

    leaked_top = gate.detect_scripts_leakage(["fractalpus", "scripts"])
    assert leaked_top["ok"] is False
    assert leaked_top["leaked_modules"] == ["scripts"]
    assert leaked_top["error"]

    leaked_sub = gate.detect_scripts_leakage(
        ["fractalpus", "scripts.foo", "scripts.bar.baz", "scripts.foo"]
    )
    assert leaked_sub["ok"] is False
    assert leaked_sub["leaked_modules"] == ["scripts.bar.baz", "scripts.foo"]
    assert leaked_sub["error"]


def test_validate_package_data_explicit_and_wheel_derived(
    gate: ModuleType, tmp_path: Path
) -> None:
    site_packages = tmp_path / "site-packages"
    data_file = site_packages / "fractalpus" / "assets" / "sample.json"
    data_file.parent.mkdir(parents=True, exist_ok=True)
    data_file.write_text("{}", encoding="utf-8")

    ok_res = gate.validate_package_data(
        [site_packages],
        expected_relative_paths=["fractalpus/assets/sample.json"],
    )
    assert ok_res["ok"] is True
    assert ok_res["checked_count"] == 1
    assert ok_res["missing"] == []

    fail_res = gate.validate_package_data(
        [site_packages],
        expected_relative_paths=[
            "fractalpus/assets/sample.json",
            "fractalpus/assets/missing.json",
        ],
    )
    assert fail_res["ok"] is False
    assert fail_res["missing"] == ["fractalpus/assets/missing.json"]
    assert fail_res["error"]

    wheel_path = tmp_path / "demo-0.0.1-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr("fractalpus/__init__.py", "")
        zf.writestr("fractalpus/assets/sample.json", "{}")
        zf.writestr("fractalpus/assets/other.txt", "hi")
        zf.writestr("fractalpus-0.0.1.dist-info/METADATA", "Name: fractalpus\n")

    wheel_fail = gate.validate_package_data([site_packages], wheel_path=wheel_path)
    assert wheel_fail["ok"] is False
    assert wheel_fail["checked_count"] == 2
    assert wheel_fail["missing"] == ["fractalpus/assets/other.txt"]

    other_file = site_packages / "fractalpus" / "assets" / "other.txt"
    other_file.write_text("hi", encoding="utf-8")
    wheel_ok = gate.validate_package_data([site_packages], wheel_path=wheel_path)
    assert wheel_ok["ok"] is True
    assert wheel_ok["checked_count"] == 2
    assert wheel_ok["missing"] == []


def test_end_to_end_zz2_modules_clean_room(gate: ModuleType) -> None:
    pytest.importorskip(
        "setuptools",
        reason="setuptools is required to build repository wheels offline via _build_backend",
    )
    receipt = gate.run_wheel_smoke_gate(
        repo_root=REPO_ROOT,
        modules=ZZ2_REQUIRED_MODULES,
        keep_temp=False,
        timeout_s=180,
    )
    assert receipt["schema_version"] == "1.0"
    assert receipt["ok"] is True, f"Clean-room gate failed: {receipt.get('errors')}"
    assert receipt["errors"] == []

    assert receipt["scripts_leakage"]["ok"] is True
    assert receipt["scripts_leakage"]["leaked_modules"] == []
    assert receipt["package_data"]["ok"] is True
    assert receipt["package_data"]["missing"] == []

    observed = {entry["module"]: entry for entry in receipt["imports"]}
    for mod in ZZ2_REQUIRED_MODULES:
        assert mod in observed
        assert observed[mod]["ok"] is True
        assert observed[mod]["in_site_packages"] is True
        assert observed[mod]["in_repo_root"] is False
        assert observed[mod]["in_staged_src"] is False
