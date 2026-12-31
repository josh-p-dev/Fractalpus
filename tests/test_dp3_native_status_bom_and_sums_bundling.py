"""DP-3B (#5633): Atomic SHA256SUMS + unified manifest bundling, sync, and verification parity."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from fractalpus.native_cutover.installer import (
    NativeBinaryInstaller,
    mirror_installed_native_binary,
)
from fractalpus.native_cutover.manager import NativeCutoverManager
from fractalpus.native_cutover.manifest import (
    BLOOD_TOOLCHAIN_VERSION,
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    UNIFIED_MANIFEST_FILENAME,
    NativeReleaseManifest,
    PlatformBinaryEntry,
    asset_name_for,
    atomic_cocommit_slot_manifests,
    installed_binary_name,
    parse_sha256sums,
    sync_native_directory_bundle,
    verify_binary_sha256,
    verify_manifest_directory,
    write_sha256sums,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


@pytest.fixture(autouse=True)
def _isolate_host_native_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Strictly isolate all DP-3 native binary tests from live host ~/.config/fractalpus/bin/."""
    fake_home = tmp_path / "isolated_home"
    fake_xdg = fake_home / ".config"
    fake_bin_dir = fake_xdg / "fractalpus" / "bin"
    fake_bin_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_xdg))
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(fake_bin_dir))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    return fake_home


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fake_pe_binary(payload: bytes = b"dp3-unified-native-test") -> bytes:
    return b"MZ" + payload


def _make_dist_bundle(
    dist_dir: Path,
    *,
    platform_name: str = "windows-x86_64",
    version: str = "1.2.3",
    payload: bytes = b"dp3-unified-native-test",
) -> tuple[bytes, str, str, str]:
    dist_dir.mkdir(parents=True, exist_ok=True)
    binary_bytes = _fake_pe_binary(payload)
    digest = _sha256_bytes(binary_bytes)
    asset = asset_name_for(UNIFIED_BINARY_TARGET, platform_name)
    installed = installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)
    (dist_dir / asset).write_bytes(binary_bytes)

    entry = PlatformBinaryEntry(
        target=UNIFIED_BINARY_TARGET,
        platform=platform_name,
        asset_name=asset,
        installed_name=installed,
        sha256=digest,
        size_bytes=len(binary_bytes),
        blood_version=BLOOD_TOOLCHAIN_VERSION,
        abi_format="PE",
    )
    manifest = NativeReleaseManifest(
        schema_version="1.0",
        version=version,
        blood_toolchain_version=BLOOD_TOOLCHAIN_VERSION,
        generated_utc="2026-12-31T00:00:00Z",
        commit_sha="0" * 40,
        entries=(entry,),
    )
    manifest.write_json(dist_dir / UNIFIED_MANIFEST_FILENAME)
    write_sha256sums([entry], dist_dir / SHA256SUMS_FILENAME, include_dual_entries=True)
    write_sha256sums([entry], dist_dir / MAIN_RELEASE_SHA256SUMS_FILENAME, include_dual_entries=True)
    return binary_bytes, digest, asset, installed


def test_sync_native_directory_bundle_cocommits_and_verifies(tmp_path: Path) -> None:
    platform_name = "windows-x86_64"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    binary_bytes = _fake_pe_binary(b"bundle-sync-v1")
    digest = _sha256_bytes(binary_bytes)
    src_bin = src_dir / installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)
    src_bin.write_bytes(binary_bytes)

    slot_dir = tmp_path / ".ops" / "native"
    receipt = sync_native_directory_bundle(
        slot_dir,
        source_binary=src_bin,
        target=UNIFIED_BINARY_TARGET,
        platform_name=platform_name,
        version="2.0.0",
        verify=True,
    )

    assert receipt["ok"] is True
    assert receipt["verified"] is True
    assert receipt["tampered"] is False
    assert receipt["reason"] == "ok"
    assert receipt["sha256"] == digest
    assert receipt["generation_id"].startswith("gen-")

    asset = asset_name_for(UNIFIED_BINARY_TARGET, platform_name)
    installed = installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)
    assert (slot_dir / installed).read_bytes() == binary_bytes
    assert (slot_dir / MAIN_RELEASE_SHA256SUMS_FILENAME).is_file()
    assert (slot_dir / SHA256SUMS_FILENAME).is_file()
    assert (slot_dir / UNIFIED_MANIFEST_FILENAME).is_file()

    for sums_name in (MAIN_RELEASE_SHA256SUMS_FILENAME, SHA256SUMS_FILENAME):
        parsed = parse_sha256sums(slot_dir / sums_name)
        assert parsed[asset] == digest
        assert parsed[installed] == digest

    manifest = NativeReleaseManifest.load_json(slot_dir / UNIFIED_MANIFEST_FILENAME)
    assert manifest.generation_id == receipt["generation_id"]
    entry = manifest.entry_for(UNIFIED_BINARY_TARGET, platform_name)
    assert entry is not None
    assert entry.sha256 == digest
    assert entry.asset_name == asset
    assert entry.installed_name == installed

    # Explicit verification returns verified=True, tampered=False with no sums_manifest_mismatch
    vr = verify_binary_sha256(
        slot_dir / installed,
        sha256sums_path=slot_dir / SHA256SUMS_FILENAME,
        fallback_sha256sums_path=slot_dir / MAIN_RELEASE_SHA256SUMS_FILENAME,
        manifest_path=slot_dir / UNIFIED_MANIFEST_FILENAME,
        target=UNIFIED_BINARY_TARGET,
        platform_name=platform_name,
    )
    assert vr.verified is True
    assert vr.tampered is False
    assert vr.reason == "ok"

    for sums_name in (SHA256SUMS_FILENAME, MAIN_RELEASE_SHA256SUMS_FILENAME):
        dir_results = verify_manifest_directory(
            slot_dir,
            sums_filename=sums_name,
            manifest_filename=UNIFIED_MANIFEST_FILENAME,
            require_manifest=True,
        )
        assert dir_results
        assert all(item.verified and not item.tampered for item in dir_results.values()), dir_results


def test_atomic_cocommit_falls_back_to_asset_name_binary(tmp_path: Path) -> None:
    platform_name = "windows-x86_64"
    slot_dir = tmp_path / ".ops" / "native"
    slot_dir.mkdir(parents=True)
    binary_bytes = _fake_pe_binary(b"asset-only-name")
    digest = _sha256_bytes(binary_bytes)
    asset = asset_name_for(UNIFIED_BINARY_TARGET, platform_name)
    (slot_dir / asset).write_bytes(binary_bytes)

    receipt = atomic_cocommit_slot_manifests(
        slot_dir,
        target=UNIFIED_BINARY_TARGET,
        platform_name=platform_name,
        version="3.0.0",
    )
    assert receipt["ok"] is True
    assert receipt["sha256"] == digest
    assert receipt["size_bytes"] == len(binary_bytes)
    dir_results = verify_manifest_directory(
        slot_dir,
        sums_filename=MAIN_RELEASE_SHA256SUMS_FILENAME,
        manifest_filename=UNIFIED_MANIFEST_FILENAME,
        require_manifest=True,
    )
    assert dir_results
    assert all(item.verified for item in dir_results.values()), dir_results


def test_installer_and_mirror_cocommit_fresh_ops_native(tmp_path: Path) -> None:
    platform_name = "windows-x86_64"
    dist_dir = tmp_path / "dist"
    _binary_bytes, digest, asset, installed = _make_dist_bundle(
        dist_dir, platform_name=platform_name, version="1.5.0"
    )
    install_root = tmp_path / "bin_root"
    repo_root = tmp_path / "repo"
    ops_native = repo_root / ".ops" / "native"
    ops_native.mkdir(parents=True)

    installer = NativeBinaryInstaller(install_root=install_root)
    res = installer.install_from_dist(
        dist_dir,
        "1.5.0",
        platform_name=platform_name,
        targets=(UNIFIED_BINARY_TARGET,),
        smoke_test=False,
        check_abi=False,
        mirror_slots=True,
        extra_mirror_slots=[ops_native],
    )
    assert res.ok is True
    assert res.verified is True

    resolved, vr = installer.resolve_verified_binary(
        UNIFIED_BINARY_TARGET, "1.5.0", platform_name=platform_name
    )
    assert resolved is not None
    assert vr.verified is True
    assert vr.tampered is False
    assert vr.actual_sha256 == digest

    for sums_name in (MAIN_RELEASE_SHA256SUMS_FILENAME, SHA256SUMS_FILENAME):
        parsed = parse_sha256sums(ops_native / sums_name)
        assert parsed[asset] == digest
        assert parsed[installed] == digest
    assert (ops_native / UNIFIED_MANIFEST_FILENAME).is_file()

    # Direct mirror call into another fresh slot also co-commits and verifies
    second_slot = tmp_path / "second_slot"
    mirror_res = mirror_installed_native_binary(
        resolved,
        target=UNIFIED_BINARY_TARGET,
        platform_name=platform_name,
        slots=[second_slot],
        include_ambient=False,
    )
    assert mirror_res["ok"] is True
    dir_results = verify_manifest_directory(
        second_slot,
        sums_filename=MAIN_RELEASE_SHA256SUMS_FILENAME,
        manifest_filename=UNIFIED_MANIFEST_FILENAME,
        require_manifest=True,
    )
    assert dir_results
    assert all(item.verified and not item.tampered for item in dir_results.values()), dir_results


def test_manager_activate_default_on_respects_unified_manifest_and_sums(tmp_path: Path) -> None:
    platform_name = "windows-x86_64"
    repo_root = tmp_path / "repo"
    slot_dir = repo_root / ".ops" / "native"
    slot_dir.mkdir(parents=True)
    src_bin = tmp_path / "fractalpus-native.exe"
    src_bin.write_bytes(_fake_pe_binary(b"manager-parity-v1"))

    sync_receipt = sync_native_directory_bundle(
        slot_dir,
        source_binary=src_bin,
        target=UNIFIED_BINARY_TARGET,
        platform_name=platform_name,
        version="1.0.0",
    )
    assert sync_receipt["verified"] is True

    # Remove prefixed SHA256SUMS so manager must use MAIN_RELEASE_SHA256SUMS_FILENAME + UNIFIED_MANIFEST_FILENAME
    (slot_dir / SHA256SUMS_FILENAME).unlink()

    mgr = NativeCutoverManager(repo_root, install_root=tmp_path / "install_root")
    hooks_json = tmp_path / "hooks.json"
    hooks_json.write_text("{}", encoding="utf-8")

    # Binary verification must succeed (fail later on missing verdict receipt, NOT on binary verification)
    res = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        binaries={UNIFIED_BINARY_TARGET: slot_dir / installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)},
        target="hooks",
    )
    assert res["checks"]["binary_verification"]["verified"] is True
    assert res["checks"]["binary_verification"]["tampered"] is False
    assert "sums_manifest_mismatch" not in str(res["reason"])

    # Now corrupt the hash in SHA256SUMS.txt and confirm manager fails closed with tampered=True
    corrupt_hash = "d" * 64
    asset = asset_name_for(UNIFIED_BINARY_TARGET, platform_name)
    installed = installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)
    (slot_dir / MAIN_RELEASE_SHA256SUMS_FILENAME).write_text(
        f"{corrupt_hash}  {asset}\n{corrupt_hash}  {installed}\n",
        encoding="utf-8",
    )
    res_tampered = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        binaries={UNIFIED_BINARY_TARGET: slot_dir / installed},
        target="hooks",
    )
    assert res_tampered["ok"] is False
    assert res_tampered["checks"]["binary_verification"]["verified"] is False
    assert res_tampered["checks"]["binary_verification"]["tampered"] is True
    assert res_tampered["checks"]["binary_verification"]["reason"] == "sums_manifest_mismatch"


def test_tampering_binary_sums_or_manifest_fails_closed(tmp_path: Path) -> None:
    platform_name = "windows-x86_64"
    src_bin = tmp_path / "fractalpus-native.exe"
    src_bin.write_bytes(_fake_pe_binary(b"untampered-bytes"))

    def _fresh_slot(name: str) -> Path:
        slot = tmp_path / name
        r = sync_native_directory_bundle(
            slot,
            source_binary=src_bin,
            target=UNIFIED_BINARY_TARGET,
            platform_name=platform_name,
            version="1.0.0",
        )
        assert r["verified"] is True
        return slot

    installed = installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)
    asset = asset_name_for(UNIFIED_BINARY_TARGET, platform_name)
    bad_hash = "e" * 64

    # 1. Tamper binary bytes
    s1 = _fresh_slot("tamper_bin")
    (s1 / installed).write_bytes(_fake_pe_binary(b"TAMPERED-bytes"))
    vr1 = verify_binary_sha256(
        s1 / installed,
        sha256sums_path=s1 / SHA256SUMS_FILENAME,
        fallback_sha256sums_path=s1 / MAIN_RELEASE_SHA256SUMS_FILENAME,
        manifest_path=s1 / UNIFIED_MANIFEST_FILENAME,
        target=UNIFIED_BINARY_TARGET,
        platform_name=platform_name,
    )
    assert vr1.verified is False
    assert vr1.tampered is True
    assert vr1.reason == "sha256_mismatch"

    # 2. Tamper only installed_name hash in SHA256SUMS.txt (asset_name remains valid)
    s2 = _fresh_slot("tamper_installed_sum")
    good_digest = parse_sha256sums(s2 / MAIN_RELEASE_SHA256SUMS_FILENAME)[asset]
    (s2 / MAIN_RELEASE_SHA256SUMS_FILENAME).write_text(
        f"{good_digest}  {asset}\n{bad_hash}  {installed}\n",
        encoding="utf-8",
    )
    dir_r2 = verify_manifest_directory(
        s2,
        sums_filename=MAIN_RELEASE_SHA256SUMS_FILENAME,
        manifest_filename=UNIFIED_MANIFEST_FILENAME,
        require_manifest=True,
    )
    assert dir_r2[installed].verified is False
    assert dir_r2[installed].tampered is True
    assert dir_r2[installed].reason == "sums_manifest_mismatch"

    # 3. Tamper fractalpus-native-SHA256SUMS.txt
    s3 = _fresh_slot("tamper_prefixed_sum")
    (s3 / SHA256SUMS_FILENAME).write_text(
        f"{bad_hash}  {asset}\n{bad_hash}  {installed}\n",
        encoding="utf-8",
    )
    vr3 = verify_binary_sha256(
        s3 / installed,
        sha256sums_path=s3 / SHA256SUMS_FILENAME,
        fallback_sha256sums_path=s3 / MAIN_RELEASE_SHA256SUMS_FILENAME,
        manifest_path=s3 / UNIFIED_MANIFEST_FILENAME,
        target=UNIFIED_BINARY_TARGET,
        platform_name=platform_name,
    )
    assert vr3.verified is False
    assert vr3.tampered is True
    assert vr3.reason == "sums_manifest_mismatch"

    # 4. Tamper unified manifest JSON hash
    s4 = _fresh_slot("tamper_manifest")
    raw_manifest = json.loads((s4 / UNIFIED_MANIFEST_FILENAME).read_text(encoding="utf-8"))
    raw_manifest["entries"][0]["sha256"] = bad_hash
    (s4 / UNIFIED_MANIFEST_FILENAME).write_text(json.dumps(raw_manifest, indent=2), encoding="utf-8")
    vr4 = verify_binary_sha256(
        s4 / installed,
        sha256sums_path=s4 / SHA256SUMS_FILENAME,
        fallback_sha256sums_path=s4 / MAIN_RELEASE_SHA256SUMS_FILENAME,
        manifest_path=s4 / UNIFIED_MANIFEST_FILENAME,
        target=UNIFIED_BINARY_TARGET,
        platform_name=platform_name,
    )
    assert vr4.verified is False
    assert vr4.tampered is True
    assert vr4.reason == "sums_manifest_mismatch"

    # 5. Missing manifest when require_manifest=True
    s5 = _fresh_slot("missing_manifest")
    (s5 / UNIFIED_MANIFEST_FILENAME).unlink()
    dir_r5 = verify_manifest_directory(
        s5,
        sums_filename=MAIN_RELEASE_SHA256SUMS_FILENAME,
        manifest_filename=UNIFIED_MANIFEST_FILENAME,
        require_manifest=True,
    )
    assert dir_r5[UNIFIED_MANIFEST_FILENAME].verified is False
    assert dir_r5[UNIFIED_MANIFEST_FILENAME].tampered is True
    assert dir_r5[UNIFIED_MANIFEST_FILENAME].reason == "manifest_absent"


def test_blood_bus_comms_if_available() -> None:
    blood_exe = shutil.which("blood")
    if blood_exe is None:
        pytest.skip("blood CLI not available on PATH in this environment")
    repo_root = Path(__file__).resolve().parents[1]
    bus_comms_dir = repo_root / "fractalpus-native" / "bus_comms"
    if not bus_comms_dir.is_dir():
        pytest.skip("fractalpus-native/bus_comms directory not present")
    proc = subprocess.run(
        [blood_exe, "test", "-k", "status_ledger_tests"],
        cwd=str(bus_comms_dir),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"blood test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
