"""Behavioral tests for ``fractalpus.doctor_cells.wheel_plugin_smoke_probe``."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.doctor_cells import plugins_env
from fractalpus.doctor_cells.wheel_plugin_smoke_probe import (
    WheelPluginSmokeReport,
    run_isolated_wheel_plugin_smoke,
)


def _write_pkg(root: Path, pkg_name: str, version: str) -> Path:
    pkg_dir = root / pkg_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    return pkg_dir


def test_isolated_import_valid_and_manifest_parity_ok(tmp_path: Path) -> None:
    site_dir = tmp_path / "site"
    _write_pkg(site_dir, "bk2_sample_pkg", "1.2.3")

    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "bk2-sample", "version": "1.2.3"}),
        encoding="utf-8",
    )

    report = run_isolated_wheel_plugin_smoke(
        package_name="bk2_sample_pkg",
        plugin_dir=plugin_dir,
        extra_pythonpath=[site_dir],
    )
    assert isinstance(report, WheelPluginSmokeReport)
    assert report.ok is True
    assert report.import_ok is True
    assert report.isolated is True
    assert report.no_user_site is True
    assert report.package_version == "1.2.3"
    assert report.parity_ok is True
    assert report.cwd_shadow_imported is False
    assert report.manifest_versions == {"plugin.json": "1.2.3"}
    assert report.mismatched_manifests == []
    assert report.corrupt_manifests == []


def test_isolated_mode_blocks_cwd_shadow(tmp_path: Path) -> None:
    real_site = tmp_path / "real_site"
    _write_pkg(real_site, "bk2_shadow_pkg", "2.0.0")

    evil_cwd = tmp_path / "evil_cwd"
    evil_cwd.mkdir()
    _write_pkg(evil_cwd, "bk2_shadow_pkg", "9.9.9")

    report = run_isolated_wheel_plugin_smoke(
        package_name="bk2_shadow_pkg",
        extra_pythonpath=[real_site],
        cwd=evil_cwd,
    )
    assert report.cwd_shadow_present is True
    assert report.cwd_shadow_imported is False
    assert report.import_ok is True
    assert report.package_version == "2.0.0"
    assert report.ok is True


def test_manifest_version_mismatch_fails_parity(tmp_path: Path) -> None:
    site_dir = tmp_path / "site"
    _write_pkg(site_dir, "bk2_mismatch_pkg", "3.1.0")

    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "bk2-mismatch", "version": "3.0.0"}),
        encoding="utf-8",
    )

    report = run_isolated_wheel_plugin_smoke(
        package_name="bk2_mismatch_pkg",
        plugin_dir=plugin_dir,
        extra_pythonpath=[site_dir],
    )
    assert report.import_ok is True
    assert report.parity_ok is False
    assert report.ok is False
    assert report.mismatched_manifests == [
        {"manifest": "plugin.json", "expected": "3.1.0", "actual": "3.0.0"}
    ]


def test_missing_manifests_fails_parity(tmp_path: Path) -> None:
    site_dir = tmp_path / "site"
    _write_pkg(site_dir, "bk2_missing_manifest_pkg", "0.5.0")

    empty_plugin_dir = tmp_path / "empty_plugin"
    empty_plugin_dir.mkdir()

    report = run_isolated_wheel_plugin_smoke(
        package_name="bk2_missing_manifest_pkg",
        plugin_dir=empty_plugin_dir,
        extra_pythonpath=[site_dir],
    )
    assert report.import_ok is True
    assert report.parity_ok is False
    assert report.ok is False
    assert "plugin.json" in report.missing_manifests


def test_atomic_receipt_export(tmp_path: Path) -> None:
    site_dir = tmp_path / "site"
    _write_pkg(site_dir, "bk2_receipt_pkg", "4.0.0")
    receipt_file = tmp_path / "out" / "smoke_receipt.json"

    report = run_isolated_wheel_plugin_smoke(
        package_name="bk2_receipt_pkg",
        extra_pythonpath=[site_dir],
        output_path=receipt_file,
    )
    assert report.ok is True
    assert report.receipt_path == str(receipt_file)
    assert receipt_file.is_file()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["package_name"] == "bk2_receipt_pkg"
    assert persisted["package_version"] == "4.0.0"
    assert persisted["ok"] is True


def test_plugins_env_cell_wires_wheel_plugin_smoke(tmp_path: Path) -> None:
    check_fn = plugins_env.CELL_CHECKS["parity.wheel_plugin_smoke"]
    ctx = {
        "plugins_dir": None,
        "apply_fix": False,
        "yes": False,
        "smoke_package_name": "bk2_missing_pkg_for_doctor_check",
    }
    res = check_fn(tmp_path, ctx)
    assert res["id"] == "parity.wheel_plugin_smoke"
    assert res["status"] == "warn"
    assert res["evidence"]["import_ok"] is False


def test_cli_doctor_runs_wheel_plugin_smoke_entrypoint(capsys, tmp_path: Path) -> None:
    from fractalpus import cli

    exit_code = cli.main(
        ["doctor", "--repo", str(tmp_path), "--check", "parity.wheel_plugin_smoke", "--json"]
    )
    assert exit_code in (0, 1)
    out = capsys.readouterr().out.strip()
    payload = json.loads(out)
    checks = payload.get("checks") or []
    smoke_checks = [c for c in checks if c.get("id") == "parity.wheel_plugin_smoke"]
    assert len(smoke_checks) == 1
    assert smoke_checks[0]["evidence"]["package_name"] == "fractalpus"
    assert smoke_checks[0]["evidence"]["isolated"] is True
