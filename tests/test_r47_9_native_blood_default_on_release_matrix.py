"""Behavioral tests for Rev47-9A native Blood release matrix, manifest, and installer.

Covers:
- .github/workflows/blood-release-matrix.yml structure, pinned Blood v0.0.23 digests,
  3-OS matrix, 3 targets, minimal permissions, and manifest/checksum emission.
- fractalpus.native_cutover.manifest generation, round-trip JSON/SHA256SUMS verification,
  1-byte tamper detection, path-traversal rejection, conflicting hash rejection, and CLI.
- Windows VCRUNTIME140.dll and PE/ELF/Mach-O ABI preflight checks (live + negative).
- fractalpus.native_cutover.installer atomic staging/install, rollback on 1-byte tamper,
  HTTPS GitHub release allowlist enforcement, and fail-closed resolve_verified_binary.
"""

from __future__ import annotations

import ast
import json
import os
import textwrap
from pathlib import Path
from typing import Any

import pytest

from fractalpus.native_cutover.installer import (
    NativeBinaryInstaller,
    validate_github_release_url,
)
from fractalpus.native_cutover.manifest import (
    BLOOD_TOOLCHAIN_TAG,
    BLOOD_TOOLCHAIN_VERSION,
    MANIFEST_FILENAME,
    NATIVE_TARGETS,
    PINNED_BLOOD_TOOLCHAIN_SHA256,
    SHA256SUMS_FILENAME,
    SUPPORTED_PLATFORMS,
    NativeReleaseManifest,
    asset_name_for,
    build_release_manifest,
    check_host_abi_preflight,
    installed_binary_name,
    main as manifest_main,
    parse_sha256sums,
    resolve_host_platform,
    sha256_file,
    verify_binary_sha256,
    verify_manifest_directory,
    write_sha256sums,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "blood-release-matrix.yml"

MAGIC_BY_PLATFORM: dict[str, bytes] = {
    "windows-x86_64": b"MZ" + b"\x90" * 62,
    "linux-x86_64": b"\x7fELF" + b"\x02\x01\x01\x00" + b"\x00" * 56,
    "macos-arm64": b"\xcf\xfa\xed\xfe" + b"\x0c\x00\x00\x01" + b"\x00" * 56,
}


def _make_fake_binary(platform_name: str, target: str) -> bytes:
    header = MAGIC_BY_PLATFORM[platform_name]
    body = f"fractalpus:{platform_name}:{target}:v1.0.0".encode("utf-8")
    return header + body


def _populate_dist_dir(
    dist_dir: Path,
    *,
    platforms: tuple[str, ...] = SUPPORTED_PLATFORMS,
    targets: tuple[str, ...] = NATIVE_TARGETS,
    version: str = "1.0.0",
    write_files: bool = True,
) -> NativeReleaseManifest:
    dist_dir.mkdir(parents=True, exist_ok=True)
    for plat in platforms:
        for target in targets:
            asset = asset_name_for(target, plat)
            path = dist_dir / asset
            path.write_bytes(_make_fake_binary(plat, target))
            if os.name == "posix" and not plat.startswith("windows-"):
                os.chmod(path, 0o755)
    manifest = build_release_manifest(
        dist_dir,
        version,
        commit_sha="0123456789abcdef0123456789abcdef01234567",
        platforms=platforms,
        targets=targets,
        require_all=True,
    )
    if write_files:
        manifest.write_json(dist_dir / MANIFEST_FILENAME)
        write_sha256sums(manifest.entries, dist_dir / SHA256SUMS_FILENAME)
    return manifest


def _load_workflow_yaml(path: Path) -> dict[str, Any]:
    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


# ---------------------------------------------------------------------------
# Wave 2 package public exports invariant
# ---------------------------------------------------------------------------


def test_wave2_package_public_exports() -> None:
    """Wave 2 ([Rev47-9D]) exports the unified native_cutover public API."""
    import fractalpus.native_cutover as native_cutover

    for name in (
        "NativeCutoverManager",
        "OracleCutoverGate",
        "NativeBinaryInstaller",
        "NativeCircuitBreaker",
        "build_release_manifest",
        "verify_manifest_directory",
        "check_host_abi_preflight",
    ):
        assert hasattr(native_cutover, name), f"Missing public export: {name}"


# ---------------------------------------------------------------------------
# GitHub Actions workflow contract tests
# ---------------------------------------------------------------------------


def test_workflow_exists_and_uses_minimal_permissions() -> None:
    assert WORKFLOW_PATH.is_file(), f"Missing workflow: {WORKFLOW_PATH}"
    wf = _load_workflow_yaml(WORKFLOW_PATH)

    # Top-level permissions must be read-only.
    assert wf.get("permissions") == {"contents": "read"}

    # Triggers: workflow_dispatch and workflow_call only (NO push tag trigger; release.yml is sole publisher).
    on_block = wf.get("on") if "on" in wf else wf.get(True)
    assert isinstance(on_block, dict)
    assert "push" not in on_block
    assert "schedule" not in on_block
    assert "workflow_dispatch" in on_block
    assert "workflow_call" in on_block
    assert not (set(on_block) - {"workflow_dispatch", "workflow_call"})
    for trigger_name in ("workflow_dispatch", "workflow_call"):
        inputs = on_block[trigger_name]["inputs"]
        assert "tag" in inputs
        assert "publish_release" in inputs
        assert inputs["publish_release"]["default"] is False

    jobs = wf["jobs"]
    assert jobs["build-native-matrix"]["permissions"] == {"contents": "read"}
    assert jobs["package-and-attest"]["permissions"] == {"contents": "read"}
    # Only the publish job gets contents: write, and it is strictly gated to workflow_dispatch.
    publish_job = jobs["publish-release"]
    assert publish_job["permissions"] == {"contents": "write"}
    publish_if = str(publish_job.get("if", ""))
    assert publish_if == "github.event_name == 'workflow_dispatch' && inputs.publish_release == true"
    step_uses = [str(s.get("uses", "")) for s in publish_job.get("steps", [])]
    assert any(u.startswith("actions/checkout@") for u in step_uses)
    raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "--repo" in raw_text


def test_blood_release_matrix_bootstrap_install_and_blood_bin_export() -> None:
    raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "bootstrap_blood.py" in raw_text
    assert '"install"' in raw_text
    assert '"--platform"' in raw_text
    assert '"--dest"' in raw_text
    assert '"--json"' in raw_text
    assert "BLOOD_BIN=" in raw_text
    assert "GITHUB_ENV" in raw_text
    assert "Cache hit" in raw_text
    assert "python -B fractalpus-native/toolchain/bootstrap_blood.py\n" not in raw_text


def _extract_inline_python_source(step: dict[str, Any]) -> str:
    run_script = str(step.get("run", ""))
    marker = "<<'PY'"
    start = run_script.index(marker) + len(marker)
    end = run_script.index("\nPY", start)
    return textwrap.dedent(run_script[start:end].lstrip("\n"))


def _step_contains_all(step: dict[str, Any], tokens: tuple[str, ...]) -> bool:
    run_script = str(step.get("run", ""))
    return all(tok in run_script for tok in tokens)


def _find_step_by_id(job: dict[str, Any], step_id: str) -> dict[str, Any]:
    return next(s for s in job["steps"] if s.get("id") == step_id)


def _find_step_by_env_keys(job: dict[str, Any], keys: set[str]) -> dict[str, Any]:
    return next(
        s for s in job["steps"] if keys.issubset(set((s.get("env") or {}).keys()))
    )


def _parse_provenance_script_contracts(script_source: str) -> tuple[set[str], dict[str, str]]:
    tree = ast.parse(script_source)
    required_native_assets: set[str] = set()
    receipts: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "required_native_names"
                    and isinstance(node.value, ast.Tuple)
                ):
                    required_native_assets = {
                        elt.value
                        for elt in node.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    }
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "verificationReceipts"
                    and isinstance(value, ast.Dict)
                ):
                    receipts = {
                        k.value: v.value
                        for k, v in zip(value.keys, value.values)
                        if isinstance(k, ast.Constant)
                        and isinstance(k.value, str)
                        and isinstance(v, ast.Constant)
                        and isinstance(v.value, str)
                    }

    return required_native_assets, receipts


def test_release_workflow_sole_publisher_with_3os_native_blood_matrix() -> None:
    release_wf_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
    assert release_wf_path.is_file(), f"Missing workflow: {release_wf_path}"
    wf = _load_workflow_yaml(release_wf_path)

    # release.yml is the sole tag-triggered publisher.
    on_block = wf.get("on") if "on" in wf else wf.get(True)
    assert isinstance(on_block, dict)
    assert on_block["push"]["tags"] == ["v*"]

    jobs = wf["jobs"]
    assert jobs.get("build-cul-windows") is not None
    native_job = jobs["build-native-blood"]
    assert native_job["permissions"] == {"contents": "read"}
    matrix_entries = native_job["strategy"]["matrix"]["include"]
    by_platform = {entry["platform"]: entry for entry in matrix_entries}
    assert set(by_platform) == {"windows-x86_64", "macos-arm64", "linux-x86_64"}
    assert by_platform["windows-x86_64"]["os"] == "windows-latest"
    assert by_platform["macos-arm64"]["os"] == "macos-latest"
    assert by_platform["linux-x86_64"]["os"] == "ubuntu-latest"

    # Fast-reuse, Windows ABI, bootstrap install, build, and smoke tests.
    reuse_step = _find_step_by_id(native_job, "native_reuse")
    assert _step_contains_all(reuse_step, ("fractalpus-native/",))

    win_preflight = next(
        s for s in native_job["steps"] if "runner.os == 'Windows'" in str(s.get("if", ""))
    )
    assert _step_contains_all(win_preflight, ("VCRUNTIME140.dll",))

    bootstrap_step = _find_step_by_env_keys(native_job, {"BLOOD_PLATFORM", "BLOOD_DEST"})
    assert _step_contains_all(
        bootstrap_step,
        ("bootstrap_blood.py", '"install"', "BLOOD_BIN="),
    )

    build_step = next(
        s
        for s in native_job["steps"]
        if {"PLATFORM", "EXE_EXT"}.issubset(set((s.get("env") or {}).keys()))
        and s.get("id") != "native_reuse"
    )
    assert _step_contains_all(
        build_step,
        (
            '"pkg", "fetch"',
            "fractalpus-native/cli",
            '"--db"',
            '"cache", "prune"',
            '"version", "--json"',
            '"self-test", "--json"',
            '"hooks", "safety"',
        ),
    )

    # Upload artifact contract.
    upload_step = next(
        s for s in native_job["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert upload_step["with"]["name"] == "native-blood-${{ matrix.platform }}"
    assert upload_step["with"]["path"] == "dist-native/fractalpus-native-*"

    # release job depends on both build jobs, downloads native-blood-*, and includes all 3 assets.
    release_job = jobs["release"]
    assert release_job["needs"] == ["build-cul-windows", "build-native-blood"]
    download_steps = [
        s for s in release_job["steps"] if str(s.get("uses", "")).startswith("actions/download-artifact@")
    ]
    native_dl = next(s for s in download_steps if s.get("with", {}).get("pattern") == "native-blood-*")
    assert native_dl["with"]["merge-multiple"] is True
    assert native_dl["with"]["path"] == "dist"

    provenance_step = next(
        s
        for s in release_job["steps"]
        if "SHA256SUMS" in str(s.get("name", "")) or "SLSA" in str(s.get("name", ""))
    )
    required_native_assets, receipts = _parse_provenance_script_contracts(
        _extract_inline_python_source(provenance_step)
    )
    assert required_native_assets == {
        "fractalpus-native-windows-x86_64.exe",
        "fractalpus-native-macos-arm64",
        "fractalpus-native-linux-x86_64",
    }
    assert receipts.get("unifiedNativeBloodBinaries") == "PASS"
    assert receipts.get("windowsGhostHandsBinaries") == "PASS"


def test_workflow_matrix_platforms_targets_and_pinned_blood_hashes() -> None:
    wf = _load_workflow_yaml(WORKFLOW_PATH)
    raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")

    build_job = wf["jobs"]["build-native-matrix"]
    assert build_job["strategy"]["fail-fast"] is False
    matrix_entries = build_job["strategy"]["matrix"]["include"]
    by_platform = {entry["platform"]: entry for entry in matrix_entries}

    assert set(by_platform) == set(SUPPORTED_PLATFORMS)
    assert by_platform["windows-x86_64"]["os"] == "windows-latest"
    assert by_platform["macos-arm64"]["os"] == "macos-latest"
    assert by_platform["linux-x86_64"]["os"] == "ubuntu-latest"

    assert BLOOD_TOOLCHAIN_VERSION == "0.0.23"
    assert BLOOD_TOOLCHAIN_TAG == "v0.0.23"

    for plat in SUPPORTED_PLATFORMS:
        pinned = PINNED_BLOOD_TOOLCHAIN_SHA256[plat]
        entry = by_platform[plat]
        assert entry["archive_name"] == pinned["archive"]
        assert entry["blood_sha256"] == pinned["sha256"]
        assert entry["blood_bin_rel"] == pinned["binary_relpath"]

    # All 3 targets and isolated Blood DB cleanup must be present.
    for target in NATIVE_TARGETS:
        slug = target.replace("_", "-")
        assert f"fractalpus-native/{target}" in raw_text
        assert f"fractalpus-{slug}-" in raw_text
    assert "--db" in raw_text
    assert "cache" in raw_text and "prune" in raw_text

    # Manifest and SHA256SUMS emission must be wired into package-and-attest.
    assert "python -B -m fractalpus.native_cutover.manifest" in raw_text
    assert SHA256SUMS_FILENAME in raw_text
    assert MANIFEST_FILENAME in raw_text
    assert "--verify-only" in raw_text
    assert "VCRUNTIME140.dll" in raw_text


# ---------------------------------------------------------------------------
# Manifest generation, round-trip, tamper & input validation tests
# ---------------------------------------------------------------------------


def test_manifest_and_sha256sums_roundtrip_all_platforms(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    manifest = _populate_dist_dir(dist_dir, version="3.9.1")
    assert len(manifest.entries) == len(SUPPORTED_PLATFORMS) * len(NATIVE_TARGETS)

    loaded = NativeReleaseManifest.load_json(dist_dir / MANIFEST_FILENAME)
    assert loaded.schema_version == manifest.schema_version
    assert loaded.version == "3.9.1"
    assert loaded.blood_toolchain_version == BLOOD_TOOLCHAIN_VERSION
    assert loaded.entries == manifest.entries

    for entry in loaded.entries:
        expected_abi = (
            "PE"
            if entry.platform == "windows-x86_64"
            else "ELF"
            if entry.platform == "linux-x86_64"
            else "Mach-O"
        )
        assert entry.abi_format == expected_abi

    sums = parse_sha256sums(dist_dir / SHA256SUMS_FILENAME)
    assert len(sums) == len(manifest.entries)
    for entry in manifest.entries:
        assert sums[entry.asset_name] == entry.sha256

    results = verify_manifest_directory(dist_dir)
    assert len(results) == len(manifest.entries)
    assert all(r.verified and not r.tampered for r in results.values())


def test_manifest_detects_one_byte_tamper_and_mismatch(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    _populate_dist_dir(dist_dir, version="3.9.1")

    victim_name = asset_name_for("hooks", "windows-x86_64")
    victim_path = dist_dir / victim_name
    original = bytearray(victim_path.read_bytes())
    original[-1] ^= 0x01
    victim_path.write_bytes(bytes(original))

    res = verify_binary_sha256(
        victim_path,
        sha256sums_path=dist_dir / SHA256SUMS_FILENAME,
        manifest_path=dist_dir / MANIFEST_FILENAME,
        asset_name=victim_name,
    )
    assert res.verified is False
    assert res.tampered is True
    assert res.reason == "sha256_mismatch"

    dir_results = verify_manifest_directory(dist_dir)
    assert dir_results[victim_name].verified is False
    assert dir_results[victim_name].tampered is True
    for name, other in dir_results.items():
        if name != victim_name:
            assert other.verified is True

    # Also verify sums vs manifest conflict is rejected fail-closed.
    sums_path = dist_dir / SHA256SUMS_FILENAME
    sums_text = sums_path.read_text(encoding="utf-8")
    fake_digest = "0" * 64
    mutated = sums_text.replace(
        parse_sha256sums(sums_path)[victim_name],
        fake_digest,
        1,
    )
    sums_path.write_text(mutated, encoding="utf-8")
    conflict = verify_binary_sha256(
        victim_path,
        sha256sums_path=sums_path,
        manifest_path=dist_dir / MANIFEST_FILENAME,
        asset_name=victim_name,
    )
    assert conflict.verified is False
    assert conflict.tampered is True
    assert conflict.reason == "sums_manifest_mismatch"


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil.exe",
        "..\\evil.exe",
        "sub/evil.exe",
        "sub\\evil.exe",
        "/etc/passwd",
        "C:\\Windows\\evil.exe",
        "good\x00evil.exe",
        "..",
        ".",
        "",
        " leading.exe",
        "trailing.exe ",
    ],
)
def test_sha256sums_rejects_path_traversal_and_unsafe_filenames(
    tmp_path: Path, bad_name: str
) -> None:
    digest = "a" * 64
    with pytest.raises(ValueError):
        write_sha256sums({bad_name: digest}, tmp_path / "SHA256SUMS.txt")

    if "\n" not in bad_name and "\r" not in bad_name:
        bad_file = tmp_path / "bad_sums.txt"
        bad_file.write_text(f"{digest}  {bad_name}\n", encoding="utf-8")
        with pytest.raises(ValueError):
            parse_sha256sums(bad_file)


def test_sha256sums_rejects_conflicting_duplicates_and_malformed_lines(tmp_path: Path) -> None:
    d1 = "a" * 64
    d2 = "b" * 64
    sums_file = tmp_path / "SHA256SUMS.txt"

    sums_file.write_text(f"{d1}  app.exe\n{d2}  app.exe\n", encoding="utf-8")
    with pytest.raises(ValueError, match="[Cc]onflicting"):
        parse_sha256sums(sums_file)

    sums_file.write_text("not-a-valid-line\n", encoding="utf-8")
    with pytest.raises(ValueError, match="[Mm]alformed"):
        parse_sha256sums(sums_file)

    sums_file.write_text("   \n\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        parse_sha256sums(sums_file)


def test_manifest_cli_generate_and_verify_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist_dir = tmp_path / "dist"
    _populate_dist_dir(dist_dir, version="3.9.1", write_files=False)

    rc = manifest_main(
        [
            "--dist-dir",
            str(dist_dir),
            "--version",
            "3.9.1",
            "--commit-sha",
            "deadbeef" * 5,
            "--require-all",
            "--json",
        ]
    )
    assert rc == 0
    gen_out = json.loads(capsys.readouterr().out)
    assert gen_out["ok"] is True
    assert gen_out["entries"] == len(SUPPORTED_PLATFORMS) * len(NATIVE_TARGETS)

    rc_verify = manifest_main(["--dist-dir", str(dist_dir), "--verify-only", "--json"])
    assert rc_verify == 0
    ver_out = json.loads(capsys.readouterr().out)
    assert ver_out["ok"] is True

    # Flip 1 byte and confirm --verify-only fails closed with exit code 1.
    victim = dist_dir / asset_name_for("autopilot", "linux-x86_64")
    raw = bytearray(victim.read_bytes())
    raw[10] ^= 0x01
    victim.write_bytes(bytes(raw))

    rc_fail = manifest_main(["--dist-dir", str(dist_dir), "--verify-only", "--json"])
    assert rc_fail == 1
    fail_out = json.loads(capsys.readouterr().out)
    assert fail_out["ok"] is False


# ---------------------------------------------------------------------------
# Host ABI preflight checks (live + negative)
# ---------------------------------------------------------------------------


def test_abi_preflight_live_host_and_windows_runtime_negative(tmp_path: Path) -> None:
    host_plat = resolve_host_platform()
    live = check_host_abi_preflight(platform_name=host_plat)
    assert live.ok is True
    if host_plat == "windows-x86_64":
        assert live.vcruntime_present is True

    # Negative check: missing VCRUNTIME140.dll in fake Windows SystemRoot.
    fake_win = tmp_path / "FakeWindows"
    (fake_win / "System32").mkdir(parents=True)
    missing_rt = check_host_abi_preflight(
        platform_name="windows-x86_64",
        system_root=fake_win,
    )
    assert missing_rt.ok is False
    assert missing_rt.vcruntime_present is False
    assert "vcruntime140_missing" in missing_rt.reason


def test_abi_preflight_magic_headers_positive_and_negative(tmp_path: Path) -> None:
    fake_win = tmp_path / "FakeWindows"
    sys32 = fake_win / "System32"
    sys32.mkdir(parents=True)
    (sys32 / "VCRUNTIME140.dll").write_bytes(b"MZstub")

    cases = [
        ("windows-x86_64", "PE", "invalid_pe_magic"),
        ("linux-x86_64", "ELF", "invalid_elf_magic"),
        ("macos-arm64", "Mach-O", "invalid_macho_magic"),
    ]
    for plat, expected_fmt, expected_err in cases:
        good = tmp_path / f"good-{plat}"
        good.write_bytes(MAGIC_BY_PLATFORM[plat])
        if os.name == "posix" and not plat.startswith("windows-"):
            os.chmod(good, 0o755)
        res_ok = check_host_abi_preflight(
            good,
            platform_name=plat,
            system_root=fake_win if plat == "windows-x86_64" else None,
        )
        assert res_ok.ok is True
        assert res_ok.binary_format == expected_fmt
        assert res_ok.binary_magic_ok is True

        bad = tmp_path / f"bad-{plat}"
        bad.write_bytes(b"NOT_A_BINARY")
        if os.name == "posix" and not plat.startswith("windows-"):
            os.chmod(bad, 0o755)
        res_bad = check_host_abi_preflight(
            bad,
            platform_name=plat,
            system_root=fake_win if plat == "windows-x86_64" else None,
        )
        assert res_bad.ok is False
        assert res_bad.binary_magic_ok is False
        assert expected_err in res_bad.reason

    # Non-existent binary path.
    absent = check_host_abi_preflight(
        tmp_path / "does-not-exist",
        platform_name="windows-x86_64",
        system_root=fake_win,
    )
    assert absent.ok is False
    assert absent.binary_magic_ok is False
    assert "binary_absent" in absent.reason


# ---------------------------------------------------------------------------
# NativeBinaryInstaller tests
# ---------------------------------------------------------------------------


def test_installer_default_bin_root_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = tmp_path / "custom-bin"
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(custom))
    assert NativeBinaryInstaller.default_bin_root() == custom
    explicit = tmp_path / "explicit-bin"
    assert NativeBinaryInstaller.default_bin_root(explicit) == explicit


def test_installer_atomic_install_and_post_install_tamper_fail_closed(tmp_path: Path) -> None:
    plat = resolve_host_platform()
    dist_dir = tmp_path / "dist"
    _populate_dist_dir(dist_dir, platforms=(plat,), version="3.9.1")

    install_root = tmp_path / ".config" / "fractalpus" / "bin"
    installer = NativeBinaryInstaller(install_root=install_root)

    res = installer.install_from_dist(
        dist_dir,
        "3.9.1",
        platform_name=plat,
        smoke_test=False,
    )
    assert res.ok is True
    assert res.rolled_back is False
    assert res.abi_preflight is not None and res.abi_preflight["ok"] is True

    vdir = installer.version_dir("3.9.1")
    assert (vdir / SHA256SUMS_FILENAME).is_file()
    assert (vdir / MANIFEST_FILENAME).is_file()
    # No leftover staging or backup dirs.
    leftovers = [p.name for p in install_root.iterdir() if p.name.startswith(".")]
    assert leftovers == []

    # verify_installed reports all 3 targets clean.
    ver_map = installer.verify_installed("3.9.1", platform_name=plat)
    assert set(ver_map) == set(NATIVE_TARGETS)
    assert all(v.verified and not v.tampered for v in ver_map.values())

    # resolve_verified_binary resolves intact binary (including auto-discovery).
    resolved, vr = installer.resolve_verified_binary("hooks", version="3.9.1", platform_name=plat)
    assert resolved is not None
    assert vr.verified is True
    resolved_auto, vr_auto = installer.resolve_verified_binary("hooks", platform_name=plat)
    assert resolved_auto == resolved
    assert vr_auto.verified is True

    # Post-install 1-byte tamper -> fail closed.
    raw = bytearray(resolved.read_bytes())
    raw[-1] ^= 0x01
    resolved.write_bytes(bytes(raw))

    blocked, vr_tampered = installer.resolve_verified_binary(
        "hooks", version="3.9.1", platform_name=plat
    )
    assert blocked is None
    assert vr_tampered.verified is False
    assert vr_tampered.tampered is True
    assert vr_tampered.reason == "sha256_mismatch"


def test_installer_rolls_back_on_source_tamper_preserving_existing_install(tmp_path: Path) -> None:
    plat = resolve_host_platform()
    dist_dir = tmp_path / "dist"
    _populate_dist_dir(dist_dir, platforms=(plat,), version="3.9.1")

    install_root = tmp_path / "bin"
    installer = NativeBinaryInstaller(install_root=install_root)

    # First install succeeds.
    first = installer.install_from_dist(dist_dir, "3.9.1", platform_name=plat, smoke_test=False)
    assert first.ok is True
    hooks_installed = installer.version_dir("3.9.1") / installed_binary_name("hooks", plat)
    good_sha = sha256_file(hooks_installed)

    # Tamper 1 byte in source dist asset and attempt re-install.
    tampered_asset = dist_dir / asset_name_for("bus_comms", plat)
    raw = bytearray(tampered_asset.read_bytes())
    raw[20] ^= 0x01
    tampered_asset.write_bytes(bytes(raw))

    second = installer.install_from_dist(dist_dir, "3.9.1", platform_name=plat, smoke_test=False)
    assert second.ok is False
    assert second.rolled_back is True
    assert "source_verification_failed" in second.reason

    # Existing valid install remains untouched and verified.
    assert sha256_file(hooks_installed) == good_sha
    resolved, vr = installer.resolve_verified_binary("hooks", version="3.9.1", platform_name=plat)
    assert resolved == hooks_installed
    assert vr.verified is True

    # Fresh install of a new version with tampered source leaves no version dir.
    fresh_fail = installer.install_from_dist(dist_dir, "3.9.2", platform_name=plat, smoke_test=False)
    assert fresh_fail.ok is False
    assert fresh_fail.rolled_back is True
    assert not installer.version_dir("3.9.2").exists()


def test_installer_rolls_back_on_corrupt_abi_magic(tmp_path: Path) -> None:
    plat = resolve_host_platform()
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    for target in NATIVE_TARGETS:
        (dist_dir / asset_name_for(target, plat)).write_bytes(b"CORRUPT_HEADER_DATA")
    manifest = build_release_manifest(
        dist_dir, "4.0.0", platforms=(plat,), require_all=True
    )
    manifest.write_json(dist_dir / MANIFEST_FILENAME)
    write_sha256sums(manifest.entries, dist_dir / SHA256SUMS_FILENAME)

    install_root = tmp_path / "bin"
    installer = NativeBinaryInstaller(install_root=install_root)
    res = installer.install_from_dist(dist_dir, "4.0.0", platform_name=plat, smoke_test=False)
    assert res.ok is False
    assert res.rolled_back is True
    assert "abi_preflight_failed" in res.reason
    assert not installer.version_dir("4.0.0").exists()
    assert [p.name for p in install_root.iterdir() if p.name.startswith(".")] == []


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/josh-p-dev/Fractalpus/releases/download/v3.9.1/fractalpus-native-SHA256SUMS.txt",
        "https://objects.githubusercontent.com/github-production-release-asset/12345",
        "https://release-assets.githubusercontent.com/asset.bin",
    ],
)
def test_validate_github_release_url_accepts_allowlisted_https(url: str) -> None:
    assert validate_github_release_url(url) == url


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://github.com/josh-p-dev/Fractalpus/releases/download/v3.9.1/file",
        "https://evil.example.com/josh-p-dev/Fractalpus/releases/download/v3.9.1/file",
        "https://127.0.0.1/releases/download/v3.9.1/file",
        "https://user:pass@github.com/josh-p-dev/Fractalpus/releases/download/v3.9.1/file",
        "https://github.com:8443/josh-p-dev/Fractalpus/releases/download/v3.9.1/file",
        "https://github.com/path with space",
        "https://github.com/path\\backslash",
        "https://github.com/bad\x00ctrl",
        "",
    ],
)
def test_validate_github_release_url_rejects_disallowed_urls(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_github_release_url(bad_url)


def test_installer_from_github_release_with_injectable_opener(tmp_path: Path) -> None:
    plat = resolve_host_platform()
    dist_dir = tmp_path / "remote_dist"
    _populate_dist_dir(dist_dir, platforms=(plat,), version="3.9.1")

    base = "https://github.com/josh-p-dev/Fractalpus/releases/download/v3.9.1"
    responses: dict[str, bytes] = {
        f"{base}/{SHA256SUMS_FILENAME}": (dist_dir / SHA256SUMS_FILENAME).read_bytes(),
        f"{base}/{MANIFEST_FILENAME}": (dist_dir / MANIFEST_FILENAME).read_bytes(),
    }
    for target in NATIVE_TARGETS:
        asset = asset_name_for(target, plat)
        responses[f"{base}/{asset}"] = (dist_dir / asset).read_bytes()

    requested_urls: list[str] = []

    def fake_opener(url: str) -> bytes:
        requested_urls.append(url)
        if url not in responses:
            raise FileNotFoundError(url)
        return responses[url]

    install_root = tmp_path / "bin"
    installer = NativeBinaryInstaller(install_root=install_root)
    res = installer.install_from_github_release(
        "3.9.1",
        platform_name=plat,
        opener=fake_opener,
        smoke_test=False,
    )
    assert res.ok is True
    assert res.rolled_back is False
    assert all(u.startswith("https://github.com/") for u in requested_urls)
    assert len(requested_urls) == 2 + len(NATIVE_TARGETS)

    resolved, vr = installer.resolve_verified_binary("bus_comms", version="3.9.1", platform_name=plat)
    assert resolved is not None
    assert vr.verified is True
