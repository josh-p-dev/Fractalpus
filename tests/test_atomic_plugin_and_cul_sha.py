"""Behavioral tests for crash-resilient atomic writes and ghost_hands_bin SHA-256 parity (#2169, #2204)."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
import zipfile

import pytest

from fractalpus.ghost_hands.binary_installer import (
    CHECKSUMS_ASSET,
    RECEIPT_FILENAME,
    WINDOWS_BUNDLE_ASSET,
    ChecksumVerificationError,
    install_ghost_hands_binaries,
    verify_installed_binaries,
)


def _build_bundle_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def test_ghost_hands_binary_install_verifies_zip_and_extracted_binary_sha256(tmp_path: Path) -> None:
    """install_ghost_hands_binaries succeeds when zip and extracted binaries match SHA256SUMS.txt."""
    cli_bytes = b"MZ-cul-cli-release-v3.7.0-payload"
    culd_bytes = b"MZ-culd-release-v3.7.0-payload"
    zip_bytes = _build_bundle_zip({"ghost-hands-cli.exe": cli_bytes, "ghost-handsd.exe": culd_bytes})

    sums_text = "\n".join(
        [
            f"{_sha256_hex(zip_bytes)}  {WINDOWS_BUNDLE_ASSET}",
            f"{_sha256_hex(cli_bytes)}  ghost-hands-cli-windows-x86_64.exe",
            f"{_sha256_hex(culd_bytes)}  ghost-handsd-windows-x86_64.exe",
        ]
    ) + "\n"

    def fake_fetch(url: str) -> bytes:
        if url.endswith(CHECKSUMS_ASSET):
            return sums_text.encode("utf-8")
        if url.endswith(WINDOWS_BUNDLE_ASSET):
            return zip_bytes
        raise AssertionError(f"Unexpected URL: {url}")

    dest = tmp_path / "bin"
    result = install_ghost_hands_binaries(
        version="v3.7.0",
        target_dir=dest,
        fetcher=fake_fetch,
        sys_platform="win32",
        machine="AMD64",
    )

    assert result["ok"] is True
    assert result["status"] == "installed"
    assert result["verified_sha256"] is True
    assert (dest / "ghost-hands-cli.exe").read_bytes() == cli_bytes
    assert (dest / "ghost-handsd.exe").read_bytes() == culd_bytes
    assert (dest / RECEIPT_FILENAME).is_file()

    status = verify_installed_binaries(dest)
    assert status["ok"] is True
    assert status["hashes"]["ghost-hands-cli.exe"] == _sha256_hex(cli_bytes)
    assert status["hashes"]["ghost-handsd.exe"] == _sha256_hex(culd_bytes)
    assert list(dest.glob(".*.tmp")) == []


def test_ghost_hands_binary_install_rejects_mismatched_extracted_binary_sha256(tmp_path: Path) -> None:
    """Fail closed when extracted binary SHA-256 differs from SHA256SUMS.txt (even if size & zip hash match)."""
    good_cli = b"MZ-cul-cli-good-v3.7.0-bytes!!"
    tampered_cli = b"MZ-cul-cli-EVIL-v3.7.0-bytes!!"  # identical byte length
    assert len(good_cli) == len(tampered_cli)
    good_culd = b"MZ-culd-good-v3.7.0-bytes!!"

    zip_bytes = _build_bundle_zip({"ghost-hands-cli.exe": tampered_cli, "ghost-handsd.exe": good_culd})
    sums_text = "\n".join(
        [
            f"{_sha256_hex(zip_bytes)}  {WINDOWS_BUNDLE_ASSET}",
            f"{_sha256_hex(good_cli)}  ghost-hands-cli-windows-x86_64.exe",
            f"{_sha256_hex(good_culd)}  ghost-handsd-windows-x86_64.exe",
        ]
    ) + "\n"

    def fake_fetch(url: str) -> bytes:
        if url.endswith(CHECKSUMS_ASSET):
            return sums_text.encode("utf-8")
        if url.endswith(WINDOWS_BUNDLE_ASSET):
            return zip_bytes
        raise AssertionError(f"Unexpected URL: {url}")

    dest = tmp_path / "bin"
    dest.mkdir()
    existing_cli = dest / "ghost-hands-cli.exe"
    existing_cli.write_bytes(b"PRIOR-KNOWN-GOOD-CLI")

    with pytest.raises(ChecksumVerificationError, match="ghost-hands-cli.exe"):
        install_ghost_hands_binaries(
            version="v3.7.0",
            target_dir=dest,
            force=True,
            fetcher=fake_fetch,
            sys_platform="win32",
            machine="AMD64",
        )

    # Prior binary must remain untouched and no receipt or temp files left behind.
    assert existing_cli.read_bytes() == b"PRIOR-KNOWN-GOOD-CLI"
    assert not (dest / RECEIPT_FILENAME).exists()
    assert list(dest.glob(".*.tmp")) == []


def test_ghost_hands_binary_install_rejects_conflicting_sha256sums_aliases(tmp_path: Path) -> None:
    """Fail closed if SHA256SUMS.txt has conflicting digests for ghost-handsd.exe and ghost-handsd-windows-x86_64.exe."""
    cli_bytes = b"MZ-cul-cli-v3.7.0"
    culd_bytes = b"MZ-culd-v3.7.0"
    zip_bytes = _build_bundle_zip({"ghost-hands-cli.exe": cli_bytes, "ghost-handsd.exe": culd_bytes})

    sums_text = "\n".join(
        [
            f"{_sha256_hex(zip_bytes)}  {WINDOWS_BUNDLE_ASSET}",
            f"{_sha256_hex(culd_bytes)}  ghost-handsd.exe",
            f"{_sha256_hex(b'different-culd')}  ghost-handsd-windows-x86_64.exe",
        ]
    ) + "\n"

    def fake_fetch(url: str) -> bytes:
        if url.endswith(CHECKSUMS_ASSET):
            return sums_text.encode("utf-8")
        if url.endswith(WINDOWS_BUNDLE_ASSET):
            return zip_bytes
        raise AssertionError(f"Unexpected URL: {url}")

    with pytest.raises(ChecksumVerificationError, match="Conflicting SHA-256"):
        install_ghost_hands_binaries(
            version="v3.7.0",
            target_dir=tmp_path / "bin",
            fetcher=fake_fetch,
            sys_platform="win32",
            machine="AMD64",
        )


def test_ghost_hands_binary_install_heals_nul_corrupted_binary_without_force(tmp_path: Path) -> None:
    """If an installed binary becomes NUL-filled on disk, verify detects it and install heals it."""
    cli_bytes = b"MZ-cul-cli-healthy-payload"
    culd_bytes = b"MZ-culd-healthy-payload"
    zip_bytes = _build_bundle_zip({"ghost-hands-cli.exe": cli_bytes, "ghost-handsd.exe": culd_bytes})

    sums_text = "\n".join(
        [
            f"{_sha256_hex(zip_bytes)}  {WINDOWS_BUNDLE_ASSET}",
            f"{_sha256_hex(cli_bytes)}  ghost-hands-cli-windows-x86_64.exe",
            f"{_sha256_hex(culd_bytes)}  ghost-handsd-windows-x86_64.exe",
        ]
    ) + "\n"

    def fake_fetch(url: str) -> bytes:
        if url.endswith(CHECKSUMS_ASSET):
            return sums_text.encode("utf-8")
        if url.endswith(WINDOWS_BUNDLE_ASSET):
            return zip_bytes
        raise AssertionError(f"Unexpected URL: {url}")

    dest = tmp_path / "bin"
    install_ghost_hands_binaries(
        version="v3.7.0",
        target_dir=dest,
        fetcher=fake_fetch,
        sys_platform="win32",
        machine="AMD64",
    )

    # Simulate NTFS BugCheck NUL-fill of ghost-handsd.exe with exact same byte size.
    (dest / "ghost-handsd.exe").write_bytes(b"\x00" * len(culd_bytes))
    assert verify_installed_binaries(dest)["ok"] is False

    healed = install_ghost_hands_binaries(
        version="v3.7.0",
        target_dir=dest,
        force=False,
        fetcher=fake_fetch,
        sys_platform="win32",
        machine="AMD64",
    )
    assert healed["ok"] is True
    assert healed["status"] == "installed"
    assert (dest / "ghost-handsd.exe").read_bytes() == culd_bytes
    assert verify_installed_binaries(dest)["ok"] is True
