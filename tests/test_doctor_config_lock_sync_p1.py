"""Regression tests for doctor config_lock_sync drift detection and remediation (#6847)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells import doctor_checks_cell


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _find_check(result: dict[str, Any], name: str) -> dict[str, Any]:
    for check in result.get("checks") or []:
        if isinstance(check, dict) and check.get("name") == name:
            return check
    raise AssertionError(f"check {name!r} not found in {result.get('checks')!r}")


def _make_plugin_root(tmp_path: Path, version: str = "5.21.27") -> Path:
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir(parents=True, exist_ok=True)
    _write_json(plugin_root / "plugin.json", {"name": "fractalpus", "version": version})
    return plugin_root


def _patch_plugin_root(monkeypatch: Any, plugin_root: Path) -> None:
    orig_cli_attr = doctor_checks_cell._cli_attr

    def _patched_cli_attr(name: str, fallback: Any) -> Any:
        if name == "find_plugin_root":
            return lambda: plugin_root
        return orig_cli_attr(name, fallback)

    monkeypatch.setattr(doctor_checks_cell, "find_plugin_root", lambda: plugin_root)
    monkeypatch.setattr(doctor_checks_cell, "_cli_attr", _patched_cli_attr)


def _run_checks(
    tmp_path: Path,
    repo_dir: Path,
    monkeypatch: Any,
    plugin_ver: str = "5.21.27",
) -> dict[str, Any]:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    plugin_root = _make_plugin_root(tmp_path, plugin_ver)
    _patch_plugin_root(monkeypatch, plugin_root)
    return doctor_checks_cell._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)


def test_config_lock_sync_pass_when_synced(tmp_path: Path, monkeypatch: Any) -> None:
    repo = tmp_path / "repo"
    _write_json(repo / ".ops" / "fractalpus.json", {"schema_version": "2"})
    _write_json(
        repo / ".ops" / "fractalpus.lock.json",
        {"schema_version": "2", "installed_version": "5.21.27", "plugin_version": "5.21.27"},
    )
    chk = _find_check(_run_checks(tmp_path, repo, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk["status"] == "PASS"


def test_config_lock_sync_v_prefix_equivalence(tmp_path: Path, monkeypatch: Any) -> None:
    repo = tmp_path / "repo"
    _write_json(repo / ".ops" / "fractalpus.json", {"schema_version": "2"})
    _write_json(
        repo / ".ops" / "fractalpus.lock.json",
        {"schema_version": "2", "installed_version": "v5.21.27", "plugin_version": "V5.21.27"},
    )
    chk = _find_check(_run_checks(tmp_path, repo, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk["status"] == "PASS"


def test_config_lock_sync_schema_mismatch_fails(tmp_path: Path, monkeypatch: Any) -> None:
    repo = tmp_path / "repo"
    _write_json(repo / ".ops" / "fractalpus.json", {"schema_version": "3"})
    _write_json(
        repo / ".ops" / "fractalpus.lock.json",
        {"schema_version": "2", "installed_version": "5.21.27"},
    )
    chk = _find_check(_run_checks(tmp_path, repo, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk["status"] == "FAIL"
    assert "schema_version" in chk["detail"]


def test_config_lock_sync_installed_version_drift_warns_with_remediation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    repo = tmp_path / "repo"
    _write_json(repo / ".ops" / "fractalpus.json", {"schema_version": "2"})
    _write_json(
        repo / ".ops" / "fractalpus.lock.json",
        {"schema_version": "2", "installed_version": "5.21.24"},
    )
    chk = _find_check(_run_checks(tmp_path, repo, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk["status"] == "WARN"
    assert "installed_version=5.21.24" in chk["detail"]
    assert "fractalpus doctor --fix" in chk["detail"]
    assert "fractalpus upgrade" in chk["detail"]


def test_config_lock_sync_plugin_version_drift_warns(tmp_path: Path, monkeypatch: Any) -> None:
    repo = tmp_path / "repo"
    _write_json(repo / ".ops" / "fractalpus.json", {"schema_version": "2"})
    _write_json(
        repo / ".ops" / "fractalpus.lock.json",
        {"schema_version": "2", "installed_version": "5.21.27", "plugin_version": "5.21.20"},
    )
    chk = _find_check(_run_checks(tmp_path, repo, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk["status"] == "WARN"
    assert "plugin_version=5.21.20" in chk["detail"]
    assert "fractalpus doctor --fix" in chk["detail"]


def test_config_lock_sync_both_versions_drift_reported_together(
    tmp_path: Path, monkeypatch: Any
) -> None:
    repo = tmp_path / "repo"
    _write_json(repo / ".ops" / "fractalpus.json", {"schema_version": "2"})
    _write_json(
        repo / ".ops" / "fractalpus.lock.json",
        {"schema_version": "2", "installed_version": "5.21.24", "plugin_version": "5.21.20"},
    )
    chk = _find_check(_run_checks(tmp_path, repo, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk["status"] == "WARN"
    assert "installed_version=5.21.24" in chk["detail"]
    assert "plugin_version=5.21.20" in chk["detail"]


def test_config_lock_sync_only_one_file_warns(tmp_path: Path, monkeypatch: Any) -> None:
    repo_cfg_only = tmp_path / "repo_cfg"
    _write_json(repo_cfg_only / ".ops" / "fractalpus.json", {"schema_version": "2"})
    chk_cfg = _find_check(_run_checks(tmp_path, repo_cfg_only, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk_cfg["status"] == "WARN"
    assert "fractalpus doctor --fix" in chk_cfg["detail"]
    assert "fractalpus upgrade" in chk_cfg["detail"]

    repo_lock_only = tmp_path / "repo_lock"
    _write_json(
        repo_lock_only / ".ops" / "fractalpus.lock.json",
        {"schema_version": "2", "installed_version": "5.21.27"},
    )
    chk_lock = _find_check(_run_checks(tmp_path, repo_lock_only, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk_lock["status"] == "WARN"
    assert "fractalpus doctor --fix" in chk_lock["detail"]


def test_config_lock_sync_non_dict_json_fails_gracefully(tmp_path: Path, monkeypatch: Any) -> None:
    repo_bad_cfg = tmp_path / "repo_bad_cfg"
    _write_json(repo_bad_cfg / ".ops" / "fractalpus.json", ["not", "a", "dict"])
    _write_json(
        repo_bad_cfg / ".ops" / "fractalpus.lock.json",
        {"schema_version": "2", "installed_version": "5.21.27"},
    )
    chk_cfg = _find_check(_run_checks(tmp_path, repo_bad_cfg, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk_cfg["status"] == "FAIL"
    assert "fractalpus.json" in chk_cfg["detail"]

    repo_bad_lock = tmp_path / "repo_bad_lock"
    _write_json(repo_bad_lock / ".ops" / "fractalpus.json", {"schema_version": "2"})
    _write_json(repo_bad_lock / ".ops" / "fractalpus.lock.json", "not-a-dict")
    chk_lock = _find_check(_run_checks(tmp_path, repo_bad_lock, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk_lock["status"] == "FAIL"
    assert "fractalpus.lock.json" in chk_lock["detail"]


def test_cmd_doctor_fix_reconciles_installed_and_plugin_version(
    tmp_path: Path, monkeypatch: Any
) -> None:
    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    plugin_root = _make_plugin_root(tmp_path, "5.21.27")
    _write_json(repo / ".ops" / "fractalpus.json", {"schema_version": "2"})
    _write_json(
        repo / ".ops" / "fractalpus.lock.json",
        {"schema_version": "2", "installed_version": "5.21.24", "plugin_version": "5.21.20"},
    )
    _patch_plugin_root(monkeypatch, plugin_root)
    args = argparse.Namespace(
        repo=str(repo),
        plugins_dir=str(plugins_dir),
        fix=True,
        json=True,
    )
    doctor_checks_cell.cmd_doctor(args)
    lock_data = json.loads((repo / ".ops" / "fractalpus.lock.json").read_text(encoding="utf-8"))
    assert lock_data["installed_version"] == "5.21.27"
    assert lock_data["plugin_version"] == "5.21.27"
    chk = _find_check(_run_checks(tmp_path, repo, monkeypatch, "5.21.27"), "config_lock_sync")
    assert chk["status"] == "PASS"
