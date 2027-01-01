"""Behavioral tests for AW-1 (#8088): packaging parity, version-skew detection, and org_bus error unmasking."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from fractalpus.doctor_cells import env_parity
from scripts import org_bus


def _load_paths_module_from(file_path: Path, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, str(file_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_org_bus_format_import_error_unmasks_module_and_type() -> None:
    exc = ModuleNotFoundError("No module named 'fractalpus.bus.missing_cell'", name="fractalpus.bus.missing_cell")
    formatted = org_bus.format_import_error(exc)
    assert "ModuleNotFoundError" in formatted
    assert "fractalpus.bus.missing_cell" in formatted
    assert "No module named" in formatted

    generic = ImportError("cannot import name 'foo' from 'bar'", name="bar")
    formatted_generic = org_bus.format_import_error(generic)
    assert "ImportError" in formatted_generic
    assert "module=bar" in formatted_generic
    assert "cannot import name 'foo'" in formatted_generic


def test_paths_module_wheel_and_checkout_layouts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("FRACTALPUS_ROOT", raising=False)
    monkeypatch.delenv("PLUGIN_ROOT", raising=False)

    src_paths = Path(env_parity.__file__).resolve().parents[1] / "_paths.py"

    # Simulated wheel layout: site-packages/fractalpus/_paths.py + _plugin_root/
    wheel_pkg = tmp_path / "site-packages" / "fractalpus"
    wheel_plugin = wheel_pkg / "_plugin_root"
    (wheel_plugin / "scripts").mkdir(parents=True)
    (wheel_plugin / "hooks").mkdir(parents=True)
    (wheel_plugin / "fractalpus.config.json").write_text("{}", encoding="utf-8")
    wheel_paths_file = wheel_pkg / "_paths.py"
    wheel_paths_file.write_text(src_paths.read_text(encoding="utf-8"), encoding="utf-8")

    wheel_mod = _load_paths_module_from(wheel_paths_file, "_test_aw1_wheel_paths")
    assert wheel_mod.get_plugin_root().resolve() == wheel_plugin.resolve()
    assert wheel_mod.get_scripts_dir().resolve() == (wheel_plugin / "scripts").resolve()
    assert wheel_mod.get_hooks_dir().resolve() == (wheel_plugin / "hooks").resolve()

    # Simulated checkout / plugin layout: <root>/fractalpus/_paths.py
    checkout_root = tmp_path / "checkout"
    checkout_pkg = checkout_root / "fractalpus"
    checkout_pkg.mkdir(parents=True)
    (checkout_root / "scripts").mkdir(parents=True)
    (checkout_root / "hooks").mkdir(parents=True)
    (checkout_root / "fractalpus.config.json").write_text("{}", encoding="utf-8")
    checkout_paths_file = checkout_pkg / "_paths.py"
    checkout_paths_file.write_text(src_paths.read_text(encoding="utf-8"), encoding="utf-8")

    checkout_mod = _load_paths_module_from(checkout_paths_file, "_test_aw1_checkout_paths")
    assert checkout_mod.get_plugin_root().resolve() == checkout_root.resolve()
    assert checkout_mod.get_scripts_dir().resolve() == (checkout_root / "scripts").resolve()
    assert checkout_mod.get_hooks_dir().resolve() == (checkout_root / "hooks").resolve()


def test_parity_version_skew_aligned_returns_ok(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.lock.json").write_text(
        json.dumps({"installed_version": "5.21.45"}),
        encoding="utf-8",
    )

    plugins_dir = tmp_path / "plugin"
    plugins_dir.mkdir(parents=True)
    (plugins_dir / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.45"}),
        encoding="utf-8",
    )

    result = env_parity.CELL_CHECKS["parity.version_skew"](
        repo_root,
        {"wheel_version": "5.21.45", "plugins_dir": plugins_dir, "apply_fix": False},
    )
    assert result["status"] == "ok"
    assert result["evidence"]["skewed"] is False
    assert result["evidence"]["versions"] == {
        "wheel": "5.21.45",
        "plugin": "5.21.45",
        "lockfile": "5.21.45",
    }


def test_parity_version_skew_detects_mismatch_loudly(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.lock.json").write_text(
        json.dumps({"installed_version": "5.21.44"}),
        encoding="utf-8",
    )

    plugins_dir = tmp_path / "plugin"
    plugins_dir.mkdir(parents=True)
    (plugins_dir / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.45"}),
        encoding="utf-8",
    )

    result = env_parity.CELL_CHECKS["parity.version_skew"](
        repo_root,
        {"wheel_version": "5.21.46", "plugins_dir": plugins_dir, "apply_fix": False},
    )
    assert result["status"] == "error"
    assert result["severity"] == "ERROR"
    assert "VERSION_SKEW" in result["symptom"]
    assert result["evidence"]["code"] == "VERSION_SKEW"
    assert result["evidence"]["skewed"] is True
    assert result["evidence"]["versions"] == {
        "wheel": "5.21.46",
        "plugin": "5.21.45",
        "lockfile": "5.21.44",
    }
    assert result["remediation"] == "fractalpus upgrade"
