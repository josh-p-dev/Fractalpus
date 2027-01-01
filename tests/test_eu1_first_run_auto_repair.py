"""Behavioral tests for EU-1 first-run doctor and auto-repair engine."""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.onboarding_cells.first_run_auto_repair import (
    FirstRunRepairReport,
    diagnose_python_shim_skew,
    run_first_run_auto_repair,
)

UTF8_BOM = b"\xef\xbb\xbf"


def _write_bytes(path: Path, data: bytes) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def _populate_workspace(root: Path) -> dict[str, bytes]:
    """Create a synthetic workspace with BOMs, missing plugin link, and secrets."""
    config_bytes = UTF8_BOM + json.dumps({"mode": "local"}).encode("utf-8")
    state_bytes = UTF8_BOM + json.dumps({"step": 1}).encode("utf-8")
    manifest_bytes = json.dumps({"name": "demo-plugin", "version": "1.0.0"}).encode(
        "utf-8"
    )
    env_bytes = b"EXAMPLE_TOKEN=placeholder\n"
    creds_bytes = UTF8_BOM + json.dumps({"token": "placeholder"}).encode("utf-8")
    id_rsa_bytes = b"synthetic-key-material\n"
    secret_pem_bytes = b"synthetic-pem-material\n"

    _write_bytes(root / ".ops" / "config.json", config_bytes)
    _write_bytes(root / ".ops" / "sub" / "state.json", state_bytes)
    _write_bytes(root / ".fractalpus" / "plugin-source" / "manifest.json", manifest_bytes)
    _write_bytes(root / ".env", env_bytes)
    _write_bytes(root / ".ops" / "credentials.json", creds_bytes)
    _write_bytes(root / "id_rsa", id_rsa_bytes)
    _write_bytes(root / "secret.pem", secret_pem_bytes)

    return {
        ".env": env_bytes,
        ".ops/credentials.json": creds_bytes,
        "id_rsa": id_rsa_bytes,
        "secret.pem": secret_pem_bytes,
        ".ops/config.json": config_bytes,
        ".ops/sub/state.json": state_bytes,
    }


def _skipped_contains(skipped_paths: list[str], name: str) -> bool:
    return any(Path(entry).name == name for entry in skipped_paths)


def test_full_repair_strips_boms_links_plugin_and_protects_secrets(
    tmp_path: Path,
) -> None:
    originals = _populate_workspace(tmp_path)

    report = run_first_run_auto_repair(tmp_path)

    assert isinstance(report, FirstRunRepairReport)
    assert report.ok is True
    assert report.dry_run is False
    assert report.repairs_applied >= 2
    assert report.errors == []

    for rel_path in (".ops/config.json", ".ops/sub/state.json"):
        target = tmp_path / rel_path
        raw = target.read_bytes()
        assert not raw.startswith(UTF8_BOM), f"BOM was not stripped from {rel_path}"
        parsed = json.loads(raw.decode("utf-8"))
        assert isinstance(parsed, dict)

    plugin_target = tmp_path / ".fractalpus" / "plugins" / "manifest.json"
    assert plugin_target.exists()
    assert json.loads(plugin_target.read_text(encoding="utf-8"))["name"] == "demo-plugin"

    for secret_rel in (".env", ".ops/credentials.json", "id_rsa", "secret.pem"):
        secret_path = tmp_path / secret_rel
        assert secret_path.read_bytes() == originals[secret_rel]
        assert _skipped_contains(report.skipped_paths, Path(secret_rel).name)

    payload = report.to_dict()
    serialized = json.dumps(payload)
    round_tripped = json.loads(serialized)
    expected_keys = {
        "schema_version",
        "workspace_root",
        "dry_run",
        "timestamp_utc",
        "repairs_applied",
        "planned_repairs",
        "python_findings",
        "plugin_findings",
        "bom_findings",
        "skipped_paths",
        "errors",
        "ok",
    }
    assert expected_keys.issubset(round_tripped.keys())
    assert round_tripped["ok"] is True


def test_dry_run_keyword_and_positional_leave_workspace_untouched(
    tmp_path: Path,
) -> None:
    originals = _populate_workspace(tmp_path)
    plugin_target = tmp_path / ".fractalpus" / "plugins" / "manifest.json"

    for report in (
        run_first_run_auto_repair(tmp_path, dry_run=True),
        run_first_run_auto_repair(tmp_path, True),
    ):
        assert report.dry_run is True
        assert report.planned_repairs >= 2
        assert report.repairs_applied == 0
        assert not plugin_target.exists()
        for rel_path, expected_bytes in originals.items():
            assert (tmp_path / rel_path).read_bytes() == expected_bytes


def test_diagnose_python_shim_skew_detects_multiple_and_windowsapps_shims(
    tmp_path: Path,
) -> None:
    windows_apps = tmp_path / "WindowsApps"
    bin_one = tmp_path / "bin_one"
    bin_two = tmp_path / "bin_two"
    windows_apps.mkdir()
    bin_one.mkdir()
    bin_two.mkdir()

    exe_names = ("python.exe", "python3.exe") if os.name == "nt" else ("python", "python3")
    for directory in (windows_apps, bin_one, bin_two):
        for name in exe_names:
            shim = directory / name
            shim.write_bytes(b"#!/usr/bin/env sh\n")
            if os.name != "nt":
                shim.chmod(shim.stat().st_mode | stat.S_IXUSR)

    path_env = os.pathsep.join([str(windows_apps), str(bin_one), str(bin_two)])
    findings = diagnose_python_shim_skew(
        path_env=path_env,
        current_executable=bin_two / exe_names[0],
    )

    assert len(findings) >= 1
    for finding in findings:
        assert {"severity", "kind", "message", "remediation"}.issubset(finding.keys())
        assert isinstance(finding["severity"], str) and finding["severity"]
        assert isinstance(finding["kind"], str) and finding["kind"]
        assert isinstance(finding["message"], str) and finding["message"]
        assert isinstance(finding["remediation"], str) and finding["remediation"]


def test_idempotency_second_run_is_noop(tmp_path: Path) -> None:
    _populate_workspace(tmp_path)

    first = run_first_run_auto_repair(tmp_path)
    assert first.ok is True
    assert first.repairs_applied >= 2

    second = run_first_run_auto_repair(tmp_path)
    assert second.ok is True
    assert second.repairs_applied == 0
    assert second.planned_repairs == 0


def test_timestamp_utc_is_valid_timezone_aware_iso8601(tmp_path: Path) -> None:
    _populate_workspace(tmp_path)

    report = run_first_run_auto_repair(tmp_path, dry_run=True)
    parsed = datetime.fromisoformat(report.timestamp_utc)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timezone.utc.utcoffset(parsed)


def test_package_consumer_entrypoint_repairs_and_protects_secrets(
    tmp_path: Path,
) -> None:
    from fractalpus.onboarding_cells import FirstRunRepairReport as PackageReport
    from fractalpus.onboarding_cells import (
        run_first_run_auto_repair as package_run_repair,
    )

    before = _populate_workspace(tmp_path)
    report = package_run_repair(tmp_path)

    assert isinstance(report, PackageReport)
    assert report.ok is True
    assert report.repairs_applied >= 2
    config_path = tmp_path / ".ops" / "config.json"
    assert not config_path.read_bytes().startswith(UTF8_BOM)
    assert json.loads(config_path.read_text(encoding="utf-8")) == {"mode": "local"}
    assert (tmp_path / ".env").read_bytes() == before[".env"]
    assert (tmp_path / ".ops" / "credentials.json").read_bytes() == before[
        ".ops/credentials.json"
    ]
    assert _skipped_contains(report.skipped_paths, ".env")
    assert _skipped_contains(report.skipped_paths, "credentials.json")
