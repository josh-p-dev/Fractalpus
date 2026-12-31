"""Tests for the Plugin Shadow (.fractalpus.backup.*) & Multi-Python Wheel Parity Audit Cell."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from fractalpus.doctor_cells import build_check_registry
from fractalpus.doctor_cells.plugin_shadow_audit import (
    CELL_CHECKS,
    audit_multi_python_wheel_parity,
    audit_plugin_shadow_backups,
)


def _make_python_wrapper(tmp_path: Path, name: str, site_dir: Path) -> Path:
    """Create a real executable wrapper that invokes sys.executable with isolated PYTHONPATH."""
    if sys.platform == "win32":
        wrapper = tmp_path / f"{name}.cmd"
        wrapper.write_text(
            f'@echo off\r\ncd /d "{site_dir}"\r\nset "PYTHONPATH={site_dir}"\r\n"{sys.executable}" -S %*\r\n',
            encoding="utf-8",
        )
        return wrapper

    wrapper = tmp_path / f"{name}.sh"
    wrapper.write_text(
        f'#!/bin/sh\ncd "{site_dir}"\nPYTHONPATH="{site_dir}" exec "{sys.executable}" -S "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


def _write_fake_fractalpus_pkg(site_dir: Path, version: str, commit_sha: str | None = None) -> None:
    pkg_dir = site_dir / "fractalpus"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    lines = [f'__version__ = "{version}"']
    if commit_sha is not None:
        lines.append(f'__commit_sha__ = "{commit_sha}"')
    (pkg_dir / "__init__.py").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_dynamic_registration_in_build_check_registry() -> None:
    registry = build_check_registry()
    assert "plugin.shadow_backups" in registry
    assert "parity.multi_python_wheel" in registry
    assert registry["plugin.shadow_backups"] is CELL_CHECKS["plugin.shadow_backups"]
    assert registry["parity.multi_python_wheel"] is CELL_CHECKS["parity.multi_python_wheel"]


def test_shadow_backups_clean_when_missing_or_empty(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does_not_exist"
    res_missing = audit_plugin_shadow_backups(plugins_dir=missing_dir)
    assert res_missing["id"] == "plugin.shadow_backups"
    assert res_missing["status"] == "ok"
    assert res_missing["severity"] == "INFO"

    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "fractalpus").mkdir(parents=True)
    (plugins_dir / "fractalpus" / "plugin.json").write_text('{"name": "fractalpus"}\n', encoding="utf-8")
    # A backup dir with no plugin/hook manifests is harmless
    (plugins_dir / ".fractalpus.backup.20260101").mkdir(parents=True)
    (plugins_dir / ".fractalpus.backup.20260101" / "README.md").write_text("archived\n", encoding="utf-8")

    res_clean = audit_plugin_shadow_backups(plugins_dir=plugins_dir)
    assert res_clean["status"] == "ok"
    assert res_clean["severity"] == "INFO"
    assert res_clean["evidence"]["shadow_dirs"] == []
    assert res_clean["evidence"]["shadow_manifests"] == []


def test_shadow_backups_detects_all_manifest_variants(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    b1 = plugins_dir / ".fractalpus.backup.20260101"
    b2 = plugins_dir / ".fractalpus.backup.20260102"
    (b1 / ".claude-plugin").mkdir(parents=True)
    (b2 / ".codex-plugin").mkdir(parents=True)

    m1 = b1 / "plugin.json"
    m2 = b1 / "hooks.json"
    m3 = b1 / ".claude-plugin" / "plugin.json"
    m4 = b2 / ".codex-plugin" / "plugin.json"
    for mf in (m1, m2, m3, m4):
        mf.write_text("{}\n", encoding="utf-8")

    res = audit_plugin_shadow_backups(plugins_dir=plugins_dir)
    assert res["id"] == "plugin.shadow_backups"
    assert res["status"] == "fail"
    assert res["severity"] == "ERROR"
    assert len(res["evidence"]["shadow_dirs"]) == 2
    found = set(res["evidence"]["shadow_manifests"])
    assert {str(m1), str(m2), str(m3), str(m4)} == found
    assert ".fractalpus.backup." in res["remediation"]


def test_multi_python_wheel_parity_matches(tmp_path: Path) -> None:
    site_a = tmp_path / "site_a"
    site_b = tmp_path / "site_b"
    site_empty = tmp_path / "site_empty"
    site_empty.mkdir()

    _write_fake_fractalpus_pkg(site_a, version="3.19.0", commit_sha="abc1234")
    _write_fake_fractalpus_pkg(site_b, version="3.19.0", commit_sha="abc1234")

    py_a = _make_python_wrapper(tmp_path, "py_a", site_a)
    py_b = _make_python_wrapper(tmp_path, "py_b", site_b)
    py_empty = _make_python_wrapper(tmp_path, "py_empty", site_empty)

    # Ensure isolated env without current repo's PYTHONPATH leaking into py_empty
    clean_env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}

    res = audit_multi_python_wheel_parity(
        interpreters=[py_a, py_b, py_empty],
        timeout_s=60.0,
        probe_env=clean_env,
    )
    assert res["id"] == "parity.multi_python_wheel"
    assert res["status"] == "ok"
    assert res["severity"] == "INFO"
    assert res["evidence"]["installed_count"] == 2
    assert res["evidence"]["versions"] == ["3.19.0"]
    assert res["evidence"]["commit_shas"] == ["abc1234"]
    assert res["evidence"]["version_skew"] is False
    assert res["evidence"]["commit_sha_skew"] is False


def test_multi_python_wheel_parity_detects_version_and_sha_skew(tmp_path: Path) -> None:
    site_old = tmp_path / "site_old"
    site_new = tmp_path / "site_new"
    _write_fake_fractalpus_pkg(site_old, version="3.18.0", commit_sha="1111111")
    _write_fake_fractalpus_pkg(site_new, version="3.19.0", commit_sha="2222222")

    py_old = _make_python_wrapper(tmp_path, "py_old", site_old)
    py_new = _make_python_wrapper(tmp_path, "py_new", site_new)
    clean_env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}

    res = audit_multi_python_wheel_parity(
        interpreters=[py_old, py_new],
        timeout_s=60.0,
        probe_env=clean_env,
    )
    assert res["id"] == "parity.multi_python_wheel"
    assert res["status"] == "fail"
    assert res["severity"] == "ERROR"
    assert res["evidence"]["version_skew"] is True
    assert res["evidence"]["commit_sha_skew"] is True
    assert res["evidence"]["versions"] == ["3.18.0", "3.19.0"]
    assert res["evidence"]["commit_shas"] == ["1111111", "2222222"]
    assert "upgrade" in res["remediation"].lower()


def test_multi_python_wheel_parity_detects_commit_sha_skew_same_version(tmp_path: Path) -> None:
    site_a = tmp_path / "site_sha_a"
    site_b = tmp_path / "site_sha_b"
    _write_fake_fractalpus_pkg(site_a, version="3.19.0", commit_sha="aaaaaaa")
    _write_fake_fractalpus_pkg(site_b, version="3.19.0", commit_sha="bbbbbbb")

    py_a = _make_python_wrapper(tmp_path, "py_sha_a", site_a)
    py_b = _make_python_wrapper(tmp_path, "py_sha_b", site_b)
    clean_env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}

    res = audit_multi_python_wheel_parity(
        interpreters=[py_a, py_b],
        timeout_s=60.0,
        probe_env=clean_env,
    )
    assert res["status"] == "fail"
    assert res["severity"] == "ERROR"
    assert res["evidence"]["version_skew"] is False
    assert res["evidence"]["commit_sha_skew"] is True
