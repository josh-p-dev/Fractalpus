"""Regression tests for UB-2 (#6742): native_cutover SHA-256 fail-closed & atomic manifest sync."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest import mock

import pytest

from fractalpus import local_self_upgrade as lsu
from hooks import native_cutover as nc


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def test_mismatch_fails_closed_and_deduplicates_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    nc._STDERR_DEDUP_CACHE.clear()
    nc._NATIVE_SHA256_CACHE.clear()

    bin_path = tmp_path / "fractalpus-native.exe"
    bin_path.write_bytes(b"real-binary-bytes")
    bad_digest = "0" * 64
    (tmp_path / "SHA256SUMS.txt").write_text(
        f"{bad_digest}  {bin_path.name}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(bin_path))
    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOK_SHA256", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_DEBUG", raising=False)

    # Call three times: must always fail closed (return None), log only once.
    assert nc.resolve_verified_native_hook_binary(include_user_bins=False) is None
    assert nc.resolve_verified_native_hook_binary(include_user_bins=False) is None
    assert nc.resolve_verified_native_hook_binary(include_user_bins=False) is None

    captured = capsys.readouterr()
    lines = [line for line in captured.err.splitlines() if "SHA-256 mismatch" in line]
    assert len(lines) == 1


def test_valid_binary_verifies_with_zero_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    nc._STDERR_DEDUP_CACHE.clear()
    nc._NATIVE_SHA256_CACHE.clear()

    payload = b"valid-native-binary"
    bin_path = tmp_path / "fractalpus-native.exe"
    bin_path.write_bytes(payload)
    good_digest = _sha256(payload)
    (tmp_path / "SHA256SUMS.txt").write_text(
        f"{good_digest}  {bin_path.name}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(bin_path))
    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOK_SHA256", raising=False)

    resolved = nc.resolve_verified_native_hook_binary(include_user_bins=False)
    assert resolved == bin_path.resolve()
    assert capsys.readouterr().err == ""


def test_stage_binary_and_manifest_atomic_syncs_both_sums_files(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    dest_dir = tmp_path / "dest"
    src_dir.mkdir()
    dest_dir.mkdir()

    payload = b"new-binary-payload-v2"
    src_bin = src_dir / "fractalpus-native.exe"
    src_bin.write_bytes(payload)
    expected = _sha256(payload)

    # Pre-populate both sums files with a stale hash and an unrelated companion entry.
    stale = "a" * 64
    other_digest = "b" * 64
    (dest_dir / "SHA256SUMS.txt").write_text(
        f"{stale}  fractalpus-native.exe\n{other_digest}  other-tool.exe\n",
        encoding="utf-8",
    )
    (dest_dir / "fractalpus-native-SHA256SUMS.txt").write_text(
        f"{stale}  fractalpus-native.exe\n",
        encoding="utf-8",
    )

    staged = lsu._stage_binary_and_manifest_atomic(
        src_bin, dest_dir, "fractalpus-native.exe", expected
    )
    assert staged.is_file()
    assert _sha256(staged.read_bytes()) == expected

    sums_text = (dest_dir / "SHA256SUMS.txt").read_text(encoding="utf-8")
    prefixed_text = (dest_dir / "fractalpus-native-SHA256SUMS.txt").read_text(encoding="utf-8")
    assert f"{expected}  fractalpus-native.exe" in sums_text
    assert f"{other_digest}  other-tool.exe" in sums_text
    assert stale not in sums_text
    assert f"{expected}  fractalpus-native.exe" in prefixed_text
    assert stale not in prefixed_text


def test_stage_binary_does_not_update_manifest_on_copy_failure(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    dest_dir = tmp_path / "dest"
    src_dir.mkdir()
    dest_dir.mkdir()

    old_payload = b"old-binary-bytes"
    new_payload = b"new-binary-bytes"
    src_bin = src_dir / "fractalpus-native.exe"
    src_bin.write_bytes(new_payload)
    dest_bin = dest_dir / "fractalpus-native.exe"
    dest_bin.write_bytes(old_payload)

    old_digest = _sha256(old_payload)
    new_digest = _sha256(new_payload)
    sums_path = dest_dir / "SHA256SUMS.txt"
    sums_path.write_text(f"{old_digest}  fractalpus-native.exe\n", encoding="utf-8")

    with (
        mock.patch.object(lsu, "_atomic_copy_file", side_effect=PermissionError("locked")),
        pytest.raises(PermissionError, match="locked"),
    ):
        lsu._stage_binary_and_manifest_atomic(
            src_bin, dest_dir, "fractalpus-native.exe", new_digest
        )

    assert sums_path.read_text(encoding="utf-8").strip() == f"{old_digest}  fractalpus-native.exe"
