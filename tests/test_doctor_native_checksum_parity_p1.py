"""Regression tests for native binary checksum lookup, candidate selection, and split-brain parity."""

from __future__ import annotations

import hashlib
import os
import platform
import sys
from pathlib import Path

import pytest

from fractalpus.doctor_cells.native_blood import (
    _find_native_binary,
    _lookup_native_sums_entry,
    audit_split_brain_parity,
)
from fractalpus.supervisor.autopilot_rpc_verifier import verify_native_binary_parity


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _host_platform_target_name(stem: str = "fractalpus-native") -> str:
    if sys.platform.lower().startswith("win"):
        os_tag, ext = "windows", ".exe"
    elif sys.platform.lower() == "darwin":
        os_tag, ext = "macos", ""
    else:
        os_tag, ext = "linux", ""
    mach = platform.machine().strip().lower()
    arch_tag = "arm64" if mach in {"arm64", "aarch64"} else "x86_64"
    return f"{stem}-{os_tag}-{arch_tag}{ext}"


def _bin_name() -> str:
    return "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"


def test_lookup_matches_platform_target_alias_with_bom(tmp_path: Path) -> None:
    bin_path = tmp_path / _bin_name()
    payload = b"native-binary-content"
    bin_path.write_bytes(payload)
    digest = _sha256_bytes(payload)
    target = _host_platform_target_name()
    sums = tmp_path / "fractalpus-native-SHA256SUMS.txt"
    sums.write_text(f"# header\n{digest}  {target}\n", encoding="utf-8-sig")

    exp, src, err = _lookup_native_sums_entry(bin_path)
    assert err is None
    assert src == "fractalpus-native-SHA256SUMS.txt"
    assert exp == digest


def test_lookup_prefers_exact_name_over_platform_alias_and_strips_prefix(tmp_path: Path) -> None:
    bin_path = tmp_path / _bin_name()
    bin_path.write_bytes(b"exact")
    exact_sha = _sha256_bytes(b"exact")
    alias_sha = _sha256_bytes(b"alias")
    target = _host_platform_target_name()
    sums = tmp_path / "SHA256SUMS.txt"
    sums.write_text(
        f"{alias_sha}  {target}\n{exact_sha}  ./bin/{bin_path.name}\n",
        encoding="utf-8",
    )

    exp, src, err = _lookup_native_sums_entry(bin_path)
    assert err is None
    assert src == "SHA256SUMS.txt"
    assert exp == exact_sha


def test_lookup_detects_manifest_conflict_and_malformed_line(tmp_path: Path) -> None:
    bin_path = tmp_path / _bin_name()
    bin_path.write_bytes(b"payload")
    d1 = _sha256_bytes(b"payload")
    d2 = _sha256_bytes(b"other")
    (tmp_path / "fractalpus-native-SHA256SUMS.txt").write_text(f"{d1}  {bin_path.name}\n", encoding="utf-8")
    (tmp_path / "SHA256SUMS.txt").write_text(f"{d2}  {bin_path.name}\n", encoding="utf-8")

    exp, src, err = _lookup_native_sums_entry(bin_path)
    assert exp is None
    assert src is None
    assert err == "checksum_manifest_conflict"

    (tmp_path / "SHA256SUMS.txt").write_text("not-a-valid-sha256-line\n", encoding="utf-8")
    exp2, src2, err2 = _lookup_native_sums_entry(bin_path)
    assert exp2 is None
    assert src2 == "SHA256SUMS.txt"
    assert err2 == "malformed_checksum_line:SHA256SUMS.txt"


def test_find_native_binary_prefers_candidate_with_sidecar_sums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path_dir = tmp_path / "path_bin"
    path_dir.mkdir()
    unverified_bin = path_dir / _bin_name()
    unverified_bin.write_bytes(b"unverified")

    ops_native = tmp_path / ".ops" / "native"
    ops_native.mkdir(parents=True)
    verified_bin = ops_native / _bin_name()
    payload = b"verified-native"
    verified_bin.write_bytes(payload)
    digest = _sha256_bytes(payload)
    (ops_native / "fractalpus-native-SHA256SUMS.txt").write_text(
        f"{digest}  {_host_platform_target_name()}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("PATH", str(path_dir))
    picked = _find_native_binary(tmp_path)
    assert picked == verified_bin


def test_native_blood_and_verifier_agree_on_verified_and_missing(tmp_path: Path) -> None:
    ops_native = tmp_path / ".ops" / "native"
    ops_native.mkdir(parents=True)
    bin_path = ops_native / _bin_name()
    payload = b"native-ok"
    bin_path.write_bytes(payload)
    digest = _sha256_bytes(payload)
    (ops_native / "fractalpus-native-SHA256SUMS.txt").write_text(
        f"{digest}  {_host_platform_target_name()}\n",
        encoding="utf-8",
    )

    audit = audit_split_brain_parity(
        tmp_path,
        python_versions=[{"interpreter": "python", "version": "1.0.0", "ok": True}],
        plugin_version="1.0.0",
        native_binary=bin_path,
        mcp_status={"tool_count": 25},
    )
    verifier = verify_native_binary_parity(
        tmp_path,
        native_binary=bin_path,
        run_selftest=False,
        run_canary=False,
    )
    assert audit["native_binary"]["verified"] is True
    assert audit["native_binary"]["error"] is None
    assert verifier["sha256_match"] is True
    assert verifier["sha256_expected"] == digest
    assert not verifier["issues"]

    # Missing checksum case: both report checksum missing consistently.
    (ops_native / "fractalpus-native-SHA256SUMS.txt").unlink()
    audit_missing = audit_split_brain_parity(
        tmp_path,
        python_versions=[{"interpreter": "python", "version": "1.0.0", "ok": True}],
        plugin_version="1.0.0",
        native_binary=bin_path,
        mcp_status={"tool_count": 25},
    )
    verifier_missing = verify_native_binary_parity(
        tmp_path,
        native_binary=bin_path,
        run_selftest=False,
        run_canary=False,
    )
    assert audit_missing["native_binary"]["verified"] is False
    assert audit_missing["native_binary"]["error"] == "checksum_missing"
    assert "native_checksum_missing" in verifier_missing["warnings"]
