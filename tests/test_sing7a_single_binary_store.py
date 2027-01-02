"""Behavioral tests for SING-7A (#9715): content-addressed native binary store,
build-stamp generator, atomic pointer swap, GC, and SHA/verb_digest drift checks.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.native_cutover import blood_path, installer

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BUILD_NATIVE_SCRIPT = _REPO_ROOT / "scripts" / "build_native.py"


def _make_fake_bin(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _win_drive_pattern() -> re.Pattern[str]:
    # Constructed dynamically to keep public hygiene clean.
    return re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")


def test_locked_old_binary_does_not_block_new_sha_install(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    pointer_path = tmp_path / "home" / ".local" / "bin" / "fractalpus-native.current"
    src_old = _make_fake_bin(tmp_path / "src" / "old.bin", b"old-binary-v1")
    src_new = _make_fake_bin(tmp_path / "src" / "new.bin", b"new-binary-v2")

    res1 = installer.install_content_addressed_binary(
        src_old,
        "aaa1111",
        store_dir=store_dir,
        pointer_path=pointer_path,
        platform_name="windows-x86_64",
    )
    assert res1["ok"] is True
    old_path = Path(res1["binary_path"])
    assert old_path.is_file()

    # Hold an exclusive-style open handle on old_path (on Windows this blocks overwrite/unlink;
    # on POSIX the immutable <sha> path guarantees old_path is never touched anyway).
    real_replace = os.replace

    def _guard_old_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst) == old_path:
            raise PermissionError(13, "WinError 32: file is in use by another process")
        real_replace(src, dst)

    with old_path.open("rb"), mock.patch("fractalpus.native_cutover.installer.os.replace", _guard_old_replace):
        res2 = installer.install_content_addressed_binary(
            src_new,
            "bbb2222",
            store_dir=store_dir,
            pointer_path=pointer_path,
            platform_name="windows-x86_64",
        )

    assert res2["ok"] is True
    new_path = Path(res2["binary_path"])
    assert new_path != old_path
    assert new_path.read_bytes() == b"new-binary-v2"
    assert old_path.read_bytes() == b"old-binary-v1"
    assert pointer_path.read_text(encoding="utf-8").strip() == str(new_path)


def test_atomic_pointer_swap_resolved_by_blood_path(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    store_dir = tmp_path / "localappdata" / "fractalpus" / "bin"
    pointer_path = fake_home / ".local" / "bin" / "fractalpus-native.current"
    src_v1 = _make_fake_bin(tmp_path / "src" / "v1.bin", b"v1")
    src_v2 = _make_fake_bin(tmp_path / "src" / "v2.bin", b"v2")

    env = {
        "HOME": str(fake_home),
        "USERPROFILE": str(fake_home),
        "LOCALAPPDATA": str(tmp_path / "localappdata"),
        "PATH": "",
    }

    r1 = installer.install_content_addressed_binary(
        src_v1,
        "111aaaa",
        store_dir=store_dir,
        pointer_path=pointer_path,
        platform_name="windows-x86_64",
    )
    assert r1["ok"] is True

    located1 = blood_path.locate_all(env=env, repo_root=tmp_path / "empty_repo", platform_name="Windows")
    assert located1["native"] == r1["binary_path"]
    assert located1["native_source"] == "pointer_file"

    r2 = installer.install_content_addressed_binary(
        src_v2,
        "222bbbb",
        store_dir=store_dir,
        pointer_path=pointer_path,
        platform_name="windows-x86_64",
    )
    assert r2["ok"] is True

    located2 = blood_path.locate_all(env=env, repo_root=tmp_path / "empty_repo", platform_name="Windows")
    assert located2["native"] == r2["binary_path"]
    assert located2["native_source"] == "pointer_file"
    assert located2["native"] != located1["native"]


def test_gc_retains_latest_two_and_active_and_skips_locked(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    pointer_path = tmp_path / "home" / ".local" / "bin" / "fractalpus-native.current"
    store_dir.mkdir(parents=True)

    # Create 5 versioned binaries with distinct monotonically increasing mtimes.
    # Order oldest -> newest: r0 (active), r1 (locked), r2 (delete), r3 (keep), r4 (keep)
    shas = ["r0active", "r1locked", "r2stale", "r3recent", "r4newest"]
    paths: dict[str, Path] = {}
    base_mtime = 1_700_000_000
    for idx, sha in enumerate(shas):
        p = _make_fake_bin(store_dir / f"fractalpus-native.{sha}.exe", f"bin-{sha}".encode())
        os.utime(p, (base_mtime + idx * 10, base_mtime + idx * 10))
        paths[sha] = p

    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    pointer_path.write_text(f"{paths['r0active']}\n", encoding="utf-8")

    real_unlink = Path.unlink

    def _mock_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == paths["r1locked"]:
            err = PermissionError(13, "Sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        real_unlink(self, missing_ok=missing_ok)

    with mock.patch.object(Path, "unlink", _mock_unlink):
        gc_res = installer.gc_content_addressed_binaries(
            store_dir=store_dir,
            keep_releases=2,
            pointer_path=pointer_path,
            platform_name="windows-x86_64",
        )

    assert gc_res["ok"] is True
    assert gc_res["keep_releases"] == 2
    assert str(paths["r4newest"]) in gc_res["kept"]
    assert str(paths["r3recent"]) in gc_res["kept"]
    assert str(paths["r0active"]) in gc_res["kept"]
    assert str(paths["r2stale"]) in gc_res["removed"]
    assert str(paths["r1locked"]) in gc_res["skipped_locked"]

    assert paths["r4newest"].is_file()
    assert paths["r3recent"].is_file()
    assert paths["r0active"].is_file()
    assert not paths["r2stale"].exists()
    assert paths["r1locked"].is_file()


def test_drift_check_matching_drifted_and_missing_stamp(tmp_path: Path) -> None:
    stamp_path = tmp_path / ".ops" / "native_stamp.json"

    # Missing .ops/native_stamp.json
    missing_res = blood_path.check_native_stamp_drift(repo_root=tmp_path)
    assert missing_res["ok"] is False
    assert missing_res["drifted"] is True
    assert "missing_stamp_file" in missing_res["reasons"]

    # Write expected stamp
    stamp_path.parent.mkdir(parents=True, exist_ok=True)
    expected = {"git_sha": "abc1234", "verb_digest": "0123456789ab", "crate_count": 10}
    stamp_path.write_text(json.dumps(expected), encoding="utf-8")

    # Matching receipt
    match_res = blood_path.check_native_stamp_drift(
        repo_root=tmp_path,
        actual_version={"git_sha": "abc1234", "verb_digest": "0123456789ab", "crate_count": 10},
    )
    assert match_res["ok"] is True
    assert match_res["drifted"] is False
    assert match_res["reasons"] == []

    # Drifted git_sha and verb_digest
    drift_res = blood_path.check_native_stamp_drift(
        repo_root=tmp_path,
        actual_version={"git_sha": "deadbee", "verb_digest": "fedcba987654", "crate_count": 10},
    )
    assert drift_res["ok"] is False
    assert drift_res["drifted"] is True
    assert any("git_sha_mismatch" in r for r in drift_res["reasons"])
    assert any("verb_digest_mismatch" in r for r in drift_res["reasons"])

    # Pure evaluation helper handles empty/None inputs
    pure_none = blood_path.evaluate_native_stamp_drift(None, expected)
    assert pure_none["drifted"] is True
    assert "missing_expected_stamp" in pure_none["reasons"]


@pytest.mark.parametrize("as_json", [False, True])
def test_build_native_stamp_only_dry_run_deterministic_and_clean(
    tmp_path: Path,
    as_json: bool,
) -> None:
    # Build a synthetic minimal fractalpus-native tree inside tmp_path.
    native_root = tmp_path / "fractalpus-native"
    cli_dir = native_root / "cli"
    cli_dir.mkdir(parents=True)
    (native_root / "workspace.blood").write_text(
        'Workspace {\n  members: [\n    ".",\n    "cli",\n    // "commented_out",\n    "kernel",\n  ],\n}\n',
        encoding="utf-8",
    )
    (cli_dir / "main.blood").write_text(
        'priv fn run_cli(args: [str]) -> u8 {\n  match cmd {\n    "bus" | "comms" => 0u8,\n    "status" => 0u8,\n    _ => 1u8,\n  }\n}\n',
        encoding="utf-8",
    )
    (cli_dir / "router.blood").write_text(
        'priv fn route_args(args: [str]) -> u8 {\n  match cmd {\n    "version" | "--version" => 0u8,\n    "health" => 0u8,\n    _ => 2u8,\n  }\n}\n',
        encoding="utf-8",
    )

    cmd = [
        sys.executable,
        str(_BUILD_NATIVE_SCRIPT),
        "--repo-root",
        str(tmp_path),
        "--git-sha",
        "cafe123",
        "--stamp-only",
        "--dry-run",
    ]
    if as_json:
        cmd.append("--json")

    run1 = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15.0)
    run2 = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15.0)
    assert run1.returncode == 0, run1.stderr
    assert run2.returncode == 0, run2.stderr
    assert run1.stdout == run2.stdout

    # Zero machine-local paths in output
    assert str(tmp_path) not in run1.stdout
    assert _win_drive_pattern().search(run1.stdout) is None

    # Disk left completely untouched
    assert not (cli_dir / "build_stamp.blood").exists()
    assert not (tmp_path / ".ops" / "native_stamp.json").exists()

    if as_json:
        payload = json.loads(run1.stdout)
        assert payload["git_sha"] == "cafe123"
        assert payload["crate_count"] == 3
        assert re.match(r"^[0-9a-f]{12}$", payload["verb_digest"])
        assert 'pub fn git_sha() -> str { "cafe123" }' in payload["blood_source"]
        assert "pub fn crate_count() -> u64 { 3 }" in payload["blood_source"]
    else:
        assert 'pub fn git_sha() -> str { "cafe123" }' in run1.stdout
        assert "pub fn crate_count() -> u64 { 3 }" in run1.stdout
        assert "pub fn verb_digest() -> str {" in run1.stdout
