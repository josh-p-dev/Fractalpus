"""Behavioral tests for runtime wiring of ``fractalpus.native.path_installer`` in ``upgrade_cmd``."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fractalpus.commands import upgrade_cmd
from fractalpus.native.path_installer import AtomicInstallResult, ShadowAuditResult


def test_sync_native_binary_path_skips_when_absent(tmp_path: Path) -> None:
    empty = upgrade_cmd._sync_native_binary_path("")
    assert empty["native_path_status"] == "skipped_no_binary"

    missing = upgrade_cmd._sync_native_binary_path(tmp_path / "does-not-exist")
    assert missing["native_path_status"] == "skipped_missing_binary"


def test_sync_native_binary_path_verifies_in_place_binary(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    binary = bin_dir / "fractalpus-native"
    binary.write_bytes(b"binary-content")

    audit_ok = ShadowAuditResult(
        ok=True,
        binary_name="fractalpus-native",
        shadowing_detected=False,
        shadowing_path=None,
        healthy_path=str(binary),
        reason="healthy_first_on_path",
    )

    with (
        patch("fractalpus.native.path_installer.default_install_dir", return_value=bin_dir),
        patch("fractalpus.native.path_installer.audit_path_shadowing", return_value=audit_ok) as mock_audit,
        patch("fractalpus.native.path_installer.install_binary_atomic") as mock_install,
    ):
        receipt = upgrade_cmd._sync_native_binary_path(binary)

    mock_audit.assert_called_once_with("fractalpus-native", target_dir=bin_dir)
    mock_install.assert_not_called()
    assert receipt["native_path_status"] == "verified"
    assert receipt["native_path_shadowing_detected"] is False
    assert receipt["native_path_healthy_path"] == str(binary)


def test_sync_native_binary_path_atomically_installs_staged_binary(tmp_path: Path) -> None:
    staged_dir = tmp_path / "staged"
    dest_dir = tmp_path / "dest"
    staged_dir.mkdir()
    dest_dir.mkdir()
    staged_bin = staged_dir / "fractalpus-native"
    staged_bin.write_bytes(b"binary-content")

    audit_ok = ShadowAuditResult(
        ok=True,
        binary_name="fractalpus-native",
        shadowing_detected=False,
        shadowing_path=None,
        healthy_path=None,
        reason="no_existing_candidates_on_path",
    )
    install_ok = AtomicInstallResult(
        ok=True,
        binary_name="fractalpus-native",
        source_path=str(staged_bin),
        target_path=str(dest_dir / "fractalpus-native"),
        sha256="abc123",
        shadowing_detected=False,
        shadowing_path=None,
        healthy_path=str(dest_dir / "fractalpus-native"),
        rolled_back=False,
        reason="ok",
    )

    with (
        patch("fractalpus.native.path_installer.default_install_dir", return_value=dest_dir),
        patch("fractalpus.native.path_installer.audit_path_shadowing", return_value=audit_ok),
        patch("fractalpus.native.path_installer.install_binary_atomic", return_value=install_ok) as mock_install,
    ):
        receipt = upgrade_cmd._sync_native_binary_path(staged_bin)

    mock_install.assert_called_once_with(
        staged_bin,
        binary_name="fractalpus-native",
        target_dir=dest_dir,
    )
    assert receipt["native_path_status"] == "installed"
    assert receipt["native_path_installed"] is True
    assert receipt["native_path_target"] == str(dest_dir / "fractalpus-native")


def test_refresh_native_blood_binaries_includes_path_receipt(tmp_path: Path) -> None:
    staged_bin = tmp_path / "fractalpus-native"
    staged_bin.write_bytes(b"binary-content")

    fake_result = SimpleNamespace(
        ok=True,
        reason="ok",
        tampered=False,
        binary_path=str(staged_bin),
    )

    class _FakeInstaller:
        def install_unified_from_github_release(self, version: str) -> SimpleNamespace:
            assert version == "5.4.6"
            return fake_result

    args = argparse.Namespace(skip_native_binaries=False, airgap=False, ref="v5.4.6")
    cli = SimpleNamespace(get_plugin_version=lambda: "5.4.6")

    with (
        patch("fractalpus.native_cutover.installer.NativeBinaryInstaller", _FakeInstaller),
        patch(
            "fractalpus.commands.upgrade_cmd._sync_native_binary_path",
            return_value={"native_path_status": "verified", "native_path_shadowing_detected": False},
        ) as mock_sync,
    ):
        out = upgrade_cmd._refresh_native_blood_binaries(args=args, payload=None, cli=cli)

    mock_sync.assert_called_once_with(str(staged_bin))
    assert out["native_binaries_refresh"] == "refreshed"
    assert out["native_path_status"] == "verified"
    assert out["native_path_shadowing_detected"] is False
