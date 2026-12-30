"""Behavioral tests for P40-1 (#5231) dual-entry SHA256SUMS parity, rename-aside install, and multi-slot mirroring."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus.doctor_cells.native_blood import (
    _lookup_native_sums_entry,
    audit_split_brain_parity,
)
from fractalpus.native_cutover.installer import (
    NativeBinaryInstaller,
    discover_native_binary_slots,
    mirror_installed_native_binary,
    replace_file_rename_aside,
)
from fractalpus.native_cutover.manifest import (
    BLOOD_TOOLCHAIN_VERSION,
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    MANIFEST_FILENAME,
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    UNIFIED_MANIFEST_FILENAME,
    NativeReleaseManifest,
    PlatformBinaryEntry,
    asset_name_for,
    installed_binary_name,
    parse_sha256sums,
    refresh_dual_sha256sums,
    verify_manifest_directory,
    write_sha256sums,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_fake_binary(platform_name: str, payload: bytes = b"p40-native-test") -> bytes:
    if platform_name == "windows-x86_64":
        return b"MZ" + payload
    if platform_name == "linux-x86_64":
        return b"\x7fELF" + payload
    if platform_name == "macos-arm64":
        return b"\xcf\xfa\xed\xfe" + payload
    return payload


def _build_entry(
    target: str,
    platform_name: str,
    data: bytes,
) -> PlatformBinaryEntry:
    abi_map = {
        "windows-x86_64": "pe",
        "linux-x86_64": "elf",
        "macos-arm64": "macho",
    }
    return PlatformBinaryEntry(
        target=target,
        platform=platform_name,
        asset_name=asset_name_for(target, platform_name),
        installed_name=installed_binary_name(target, platform_name),
        sha256=_sha256_bytes(data),
        size_bytes=len(data),
        abi_format=abi_map.get(platform_name, ""),
    )


class _FakeHTTPResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200) -> None:
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Length": str(len(data))}

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *args: object) -> bool:
        self.close()
        return False


class _FakeOpener:
    def __init__(self, routes: dict[str, bytes]) -> None:
        self._routes = routes
        self.requested_urls: list[str] = []

    def open(self, request: Any, timeout: float = 60.0) -> _FakeHTTPResponse:
        url = request.full_url if hasattr(request, "full_url") else str(request)
        self.requested_urls.append(url)
        if url not in self._routes:
            raise FileNotFoundError(f"404 Not Found: {url}")
        return _FakeHTTPResponse(self._routes[url])


# ---------------------------------------------------------------------------
# 1. Dual-entry SHA256SUMS.txt & fractalpus-native-SHA256SUMS.txt parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "platform_name",
    ["windows-x86_64", "linux-x86_64", "macos-arm64"],
)
def test_write_sha256sums_include_dual_entries_cross_platform(
    tmp_path: Path, platform_name: str
) -> None:
    payload = _make_fake_binary(platform_name)
    entry = _build_entry(UNIFIED_BINARY_TARGET, platform_name, payload)
    out = tmp_path / MAIN_RELEASE_SHA256SUMS_FILENAME

    write_sha256sums([entry], out, include_dual_entries=True)
    parsed = parse_sha256sums(out)

    assert entry.asset_name in parsed
    assert entry.installed_name in parsed
    assert parsed[entry.asset_name] == entry.sha256
    assert parsed[entry.installed_name] == entry.sha256


def test_refresh_dual_sha256sums_preserves_unrelated_entries(tmp_path: Path) -> None:
    other_name = "other-tool.bin"
    other_sha = "a" * 64
    new_sha = "b" * 64

    for fname in (MAIN_RELEASE_SHA256SUMS_FILENAME, SHA256SUMS_FILENAME):
        (tmp_path / fname).write_text(
            f"{other_sha}  {other_name}\n{'c' * 64}  fractalpus-native.exe\n",
            encoding="utf-8",
        )

    receipt = refresh_dual_sha256sums(
        tmp_path,
        target=UNIFIED_BINARY_TARGET,
        platform_name="windows-x86_64",
        sha256=new_sha,
        include_prefixed_file=True,
    )

    assert receipt["ok"] is True
    assert receipt["asset_name"] == "fractalpus-native-windows-x86_64.exe"
    assert receipt["installed_name"] == "fractalpus-native.exe"
    assert receipt["sha256"] == new_sha
    assert len(receipt["updated_files"]) == 2

    for fname in (MAIN_RELEASE_SHA256SUMS_FILENAME, SHA256SUMS_FILENAME):
        parsed = parse_sha256sums(tmp_path / fname)
        assert parsed[other_name] == other_sha
        assert parsed["fractalpus-native-windows-x86_64.exe"] == new_sha
        assert parsed["fractalpus-native.exe"] == new_sha


@pytest.mark.parametrize(
    "platform_name",
    ["windows-x86_64", "linux-x86_64", "macos-arm64"],
)
def test_verify_manifest_directory_passes_with_dual_entries_installed_name_only(
    tmp_path: Path, platform_name: str
) -> None:
    payload = _make_fake_binary(platform_name)
    entry = _build_entry(UNIFIED_BINARY_TARGET, platform_name, payload)
    # Only the installed binary name exists on disk (no asset_name copy).
    (tmp_path / entry.installed_name).write_bytes(payload)

    manifest = NativeReleaseManifest(
        schema_version="1.0",
        version="1.0.0",
        blood_toolchain_version=BLOOD_TOOLCHAIN_VERSION,
        generated_utc="2026-12-30T00:00:00Z",
        commit_sha="0" * 40,
        entries=(entry,),
    )
    manifest.write_json(tmp_path / MANIFEST_FILENAME)
    write_sha256sums([entry], tmp_path / SHA256SUMS_FILENAME, include_dual_entries=True)
    write_sha256sums([entry], tmp_path / MAIN_RELEASE_SHA256SUMS_FILENAME, include_dual_entries=True)

    for sums_name in (SHA256SUMS_FILENAME, MAIN_RELEASE_SHA256SUMS_FILENAME):
        results = verify_manifest_directory(
            tmp_path,
            sums_filename=sums_name,
            manifest_filename=MANIFEST_FILENAME,
            require_manifest=True,
        )
        assert results
        assert all(item.verified for item in results.values()), results


# ---------------------------------------------------------------------------
# 2. Windows rename-aside installation & parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "lock_exc",
    [
        PermissionError(13, "Access is denied"),
        OSError(13, "Sharing violation"),
    ],
)
def test_replace_file_rename_aside_handles_locked_dest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_exc: OSError
) -> None:
    if isinstance(lock_exc, OSError) and not isinstance(lock_exc, PermissionError):
        lock_exc.winerror = 32  # type: ignore[attr-defined]
    else:
        lock_exc.winerror = 5  # type: ignore[attr-defined]

    src = tmp_path / "new.exe"
    dest = tmp_path / "fractalpus-native.exe"
    src.write_bytes(b"MZ-new-binary")
    dest.write_bytes(b"MZ-old-binary")

    real_replace = os.replace
    state = {"blocked_once": False}

    def _fake_replace(src_p: Any, dst_p: Any) -> None:
        if (
            not state["blocked_once"]
            and Path(dst_p) == dest
            and Path(src_p).name.startswith(".tmp.")
        ):
            state["blocked_once"] = True
            raise lock_exc
        real_replace(src_p, dst_p)

    monkeypatch.setattr(os, "replace", _fake_replace)

    result = replace_file_rename_aside(src, dest)
    assert result["ok"] is True
    assert result["method"] == "rename_aside"
    assert result["aside_path"] is not None
    assert ".old." in Path(result["aside_path"]).name
    assert dest.read_bytes() == b"MZ-new-binary"


def test_install_from_dist_locked_target_dir_fallback_writes_dual_sums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform_name = "windows-x86_64"
    old_payload = _make_fake_binary(platform_name, b"-old-version")
    new_payload = _make_fake_binary(platform_name, b"-new-version")
    new_sha = _sha256_bytes(new_payload)
    entry = _build_entry(UNIFIED_BINARY_TARGET, platform_name, new_payload)

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / entry.asset_name).write_bytes(new_payload)
    manifest = NativeReleaseManifest(
        schema_version="1.0",
        version="2.0.0",
        blood_toolchain_version=BLOOD_TOOLCHAIN_VERSION,
        generated_utc="2026-12-30T00:00:00Z",
        commit_sha="1" * 40,
        entries=(entry,),
    )
    manifest.write_json(dist_dir / MANIFEST_FILENAME)
    write_sha256sums([entry], dist_dir / SHA256SUMS_FILENAME)

    install_root = tmp_path / "install_root"
    installer = NativeBinaryInstaller(install_root=install_root)
    target_dir = installer.version_dir("2.0.0")
    target_dir.mkdir(parents=True)
    (target_dir / entry.installed_name).write_bytes(old_payload)

    real_replace = os.replace

    def _fail_dir_swap(src_p: Any, dst_p: Any) -> None:
        if Path(src_p) == target_dir:
            exc = PermissionError(13, "Directory contains locked binary")
            exc.winerror = 5  # type: ignore[attr-defined]
            raise exc
        real_replace(src_p, dst_p)

    monkeypatch.setattr(os, "replace", _fail_dir_swap)

    res = installer.install_from_dist(
        dist_dir,
        version="2.0.0",
        platform_name=platform_name,
        smoke_test=False,
        check_abi=False,
    )
    assert res.ok is True
    installed_bin = target_dir / entry.installed_name
    assert installed_bin.read_bytes() == new_payload

    for sums_name in (MAIN_RELEASE_SHA256SUMS_FILENAME, SHA256SUMS_FILENAME):
        parsed = parse_sha256sums(target_dir / sums_name)
        assert parsed[entry.asset_name] == new_sha
        assert parsed[entry.installed_name] == new_sha


# ---------------------------------------------------------------------------
# 3. Automatic multi-slot discovery & fail-safe mirroring
# ---------------------------------------------------------------------------


def test_discover_native_binary_slots_deduplicates_expected_locations(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    repo_root = tmp_path / "repo"
    py_dir = tmp_path / "python"
    py_scripts = py_dir / ("Scripts" if os.name == "nt" else "bin")
    local_bin = home_dir / ".local" / "bin"
    repo_native = repo_root / ".ops" / "native"
    config_bin = home_dir / ".config" / "fractalpus" / "bin"

    for d in (py_scripts, local_bin, repo_native, config_bin):
        d.mkdir(parents=True, exist_ok=True)

    py_exe = py_dir / ("python.exe" if os.name == "nt" else "python3")
    py_exe.write_bytes(b"")

    slots = discover_native_binary_slots(
        primary_dir=repo_native,
        repo_root=repo_root,
        home_dir=home_dir,
        python_executable=py_exe,
        extra_slots=[repo_native, local_bin],
        include_ambient=True,
    )
    norm_slots = [os.path.normcase(os.path.abspath(str(p))) for p in slots]
    assert len(norm_slots) == len(set(norm_slots))
    for expected in (py_scripts, local_bin, repo_native, config_bin):
        assert os.path.normcase(os.path.abspath(str(expected))) in norm_slots


def test_install_unified_from_github_release_mirrors_binary_and_dual_sums(
    tmp_path: Path,
) -> None:
    platform_name = "linux-x86_64"
    payload = _make_fake_binary(platform_name, b"-unified-p40")
    digest = _sha256_bytes(payload)
    entry = _build_entry(UNIFIED_BINARY_TARGET, platform_name, payload)

    home_dir = tmp_path / "home"
    repo_root = tmp_path / "repo"
    py_dir = tmp_path / "python"
    py_scripts = py_dir / ("Scripts" if os.name == "nt" else "bin")
    local_bin = home_dir / ".local" / "bin"
    repo_native = repo_root / ".ops" / "native"
    config_bin = home_dir / ".config" / "fractalpus" / "bin"
    for d in (py_scripts, local_bin, repo_native, config_bin):
        d.mkdir(parents=True, exist_ok=True)
    py_exe = py_dir / ("python.exe" if os.name == "nt" else "python3")
    py_exe.write_bytes(b"")

    base_url = "https://github.com/josh-p-dev/Fractalpus/releases/download/v3.1.0"
    manifest_dict = {
        "schema_version": "1.0",
        "version": "3.1.0",
        "blood_toolchain_version": BLOOD_TOOLCHAIN_VERSION,
        "generated_utc": "2026-12-30T00:00:00Z",
        "commit_sha": "2" * 40,
        "entries": [entry.to_dict()],
    }
    sums_text = f"{digest}  {entry.asset_name}\n{digest}  {entry.installed_name}\n"
    opener = _FakeOpener(
        {
            f"{base_url}/{MAIN_RELEASE_SHA256SUMS_FILENAME}": sums_text.encode("utf-8"),
            f"{base_url}/{UNIFIED_MANIFEST_FILENAME}": json.dumps(manifest_dict).encode("utf-8"),
            f"{base_url}/{entry.asset_name}": payload,
        }
    )

    installer = NativeBinaryInstaller(install_root=tmp_path / "install_root")
    res = installer.install_unified_from_github_release(
        "3.1.0",
        platform_name=platform_name,
        opener=opener,
        smoke_test=False,
        check_abi=False,
        mirror_slots=True,
        repo_root=repo_root,
        home_dir=home_dir,
        python_executable=py_exe,
    )

    assert res.ok is True
    assert res.mirror_receipt is not None
    assert res.mirror_receipt["ok"] is True
    assert res.mirror_receipt["targets"][UNIFIED_BINARY_TARGET]["unwritable_slots"] == []

    for slot in (py_scripts, local_bin, repo_native, config_bin):
        mirrored_bin = slot / entry.installed_name
        assert mirrored_bin.is_file()
        assert mirrored_bin.read_bytes() == payload
        for sums_name in (MAIN_RELEASE_SHA256SUMS_FILENAME, SHA256SUMS_FILENAME):
            parsed = parse_sha256sums(slot / sums_name)
            assert parsed[entry.asset_name] == digest
            assert parsed[entry.installed_name] == digest


def test_mirror_installed_native_binary_unwritable_secondary_slot_failsafe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform_name = "linux-x86_64"
    payload = _make_fake_binary(platform_name, b"-failsafe")
    digest = _sha256_bytes(payload)
    installed_name = installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)
    asset_name = asset_name_for(UNIFIED_BINARY_TARGET, platform_name)

    primary = tmp_path / "primary"
    writable = tmp_path / "writable"
    locked = tmp_path / "locked"
    for d in (primary, writable, locked):
        d.mkdir()
    src_bin = primary / installed_name
    src_bin.write_bytes(payload)

    real_replace = replace_file_rename_aside

    def _block_locked(src: Path | str, dest: Path | str, **kwargs: Any) -> dict[str, Any]:
        if Path(dest).parent == locked:
            return {
                "ok": False,
                "path": str(dest),
                "method": "failed",
                "error": "PermissionError: simulated unwritable secondary slot",
            }
        return real_replace(src, dest, **kwargs)

    monkeypatch.setattr("fractalpus.native_cutover.installer.replace_file_rename_aside", _block_locked)

    receipt = mirror_installed_native_binary(
        src_bin,
        target=UNIFIED_BINARY_TARGET,
        platform_name=platform_name,
        sha256=digest,
        slots=[primary, writable, locked],
        primary_dir=primary,
    )

    assert receipt["ok"] is True
    assert receipt["primary_ok"] is True
    assert str(locked) in receipt["unwritable_slots"]
    assert str(primary) in receipt["mirrored_slots"]
    assert str(writable) in receipt["mirrored_slots"]

    for slot in (primary, writable):
        assert (slot / installed_name).read_bytes() == payload
        for sums_name in (MAIN_RELEASE_SHA256SUMS_FILENAME, SHA256SUMS_FILENAME):
            parsed = parse_sha256sums(slot / sums_name)
            assert parsed[asset_name] == digest
            assert parsed[installed_name] == digest


# ---------------------------------------------------------------------------
# 4. doctor --check parity.split_brain compatibility
# ---------------------------------------------------------------------------


def test_doctor_split_brain_parity_verifies_primary_and_mirrored_slots(
    tmp_path: Path,
) -> None:
    platform_name = "windows-x86_64"
    payload = _make_fake_binary(platform_name, b"-doctor-parity")
    digest = _sha256_bytes(payload)
    installed_name = installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)

    primary = tmp_path / "primary"
    mirrored = tmp_path / "mirrored"
    primary.mkdir()
    mirrored.mkdir()
    primary_bin = primary / installed_name
    primary_bin.write_bytes(payload)

    mirror_installed_native_binary(
        primary_bin,
        target=UNIFIED_BINARY_TARGET,
        platform_name=platform_name,
        sha256=digest,
        slots=[primary, mirrored],
        primary_dir=primary,
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    for bin_path in (primary_bin, mirrored / installed_name):
        exp_sha, sums_file, err = _lookup_native_sums_entry(bin_path)
        assert err is None
        assert exp_sha == digest
        assert sums_file in (SHA256SUMS_FILENAME, MAIN_RELEASE_SHA256SUMS_FILENAME)

        audit = audit_split_brain_parity(
            repo_root,
            python_versions=[{"interpreter": "python", "version": "1.0.0", "ok": True}],
            plugin_version="1.0.0",
            native_binary=bin_path,
            mcp_status={"tool_count": 25, "repo_root": str(repo_root)},
        )
        assert audit["native_binary"]["verified"] is True
        assert audit["native_binary"]["error"] is None
        assert not any(m.startswith("native_binary_integrity") for m in audit["mismatches"])
