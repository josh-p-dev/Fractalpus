"""Behavioral test suite for Blood 1E toolchain bootstrap, lockfile, hazard-scan, upgrade-diff, and CI workflow."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLCHAIN_DIR = REPO_ROOT / "fractalpus-native" / "toolchain"
BOOTSTRAP = TOOLCHAIN_DIR / "bootstrap_blood.py"
LOCKFILE_PATH = TOOLCHAIN_DIR / "toolchain.lock.json"
SHA256SUMS_PATH = TOOLCHAIN_DIR / "SHA256SUMS.txt"
BLOOD_VERSION_PATH = TOOLCHAIN_DIR / "BLOOD_VERSION"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "blood-ci.yml"
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"


def load_bootstrap_module() -> Any:
    """Dynamically load bootstrap_blood.py without mutating sys.path."""
    assert BOOTSTRAP.is_file(), f"Missing bootstrap script: {BOOTSTRAP}"
    spec = importlib.util.spec_from_file_location("bootstrap_blood_1e", BOOTSTRAP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def run_cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run bootstrap_blood.py via subprocess with -B (no bytecode)."""
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, "-B", str(BOOTSTRAP), *args],
        capture_output=True,
        text=True,
        env=merged_env,
        cwd=str(REPO_ROOT),
        check=False,
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def parse_sha256sums(text: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        assert len(parts) == 2, f"Malformed SHA256SUMS line: {line!r}"
        digest, filename = parts
        assert re.fullmatch(r"[0-9a-f]{64}", digest), f"Invalid SHA-256 hex: {digest!r}"
        mapping[filename] = digest
    return mapping


def write_synthetic_lock_and_sums(
    tmp_path: Path,
    platform_key: str,
    archive_name: str,
    archive_path: Path,
    binary_relpath: str,
    std_store_relpath: str,
    override_lock_sha: str | None = None,
    override_sums_sha: str | None = None,
) -> tuple[Path, Path]:
    """Create deterministic temp toolchain.lock.json and SHA256SUMS.txt fixtures."""
    digest = sha256_file(archive_path)
    lock_sha = override_lock_sha or digest
    sums_sha = override_sums_sha or digest

    lock_data = {
        "schema_version": "1.0",
        "version": "0.0.23",
        "tag": "v0.0.23",
        "repo": "anomalyco/blood",
        "license": "MIT",
        "cache_format": 36,
        "oldest_checkout_pin": "0.0.23",
        "platforms": {
            platform_key: {
                "archive": archive_name,
                "url": f"https://github.com/anomalyco/blood/releases/download/v0.0.23/{archive_name}",
                "size_bytes": archive_path.stat().st_size,
                "sha256": lock_sha,
                "binary_relpath": binary_relpath,
                "std_store_relpath": std_store_relpath,
            }
        },
        "release_metadata": {},
    }
    lock_path = tmp_path / "toolchain.lock.json"
    sums_path = tmp_path / "SHA256SUMS.txt"
    lock_path.write_text(json.dumps(lock_data, indent=2) + "\n", encoding="utf-8")
    sums_path.write_text(f"{sums_sha}  {archive_name}\n", encoding="utf-8")
    return lock_path, sums_path


def make_synthetic_windows_zip(path: Path) -> Path:
    """Create a valid synthetic Windows Blood zip archive."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bin/blood.exe", b"MZ\x90\x00synthetic-blood-exe")
        zf.writestr("share/blood/std-store/sysroot.k2", b"synthetic-sysroot-k2")
    return path


def make_synthetic_posix_targz(path: Path) -> Path:
    """Create a valid synthetic POSIX Blood tar.gz archive."""
    with tarfile.open(path, "w:gz") as tf:
        bin_data = b"#!/bin/sh\necho blood 0.0.23\n"
        ti_bin = tarfile.TarInfo(name="blood")
        ti_bin.size = len(bin_data)
        ti_bin.mode = 0o644  # Intentionally non-executable to verify bootstrap chmod +x
        tf.addfile(ti_bin, io.BytesIO(bin_data))

        sysroot_data = b"synthetic-sysroot-k2"
        ti_sys = tarfile.TarInfo(name="std-store/sysroot.k2")
        ti_sys.size = len(sysroot_data)
        ti_sys.mode = 0o644
        tf.addfile(ti_sys, io.BytesIO(sysroot_data))
    return path


# ---------------------------------------------------------------------------
# 1. Lockfile integrity
# ---------------------------------------------------------------------------


def test_lockfile_checksums_and_version_agreement() -> None:
    """Verify toolchain.lock.json <-> SHA256SUMS.txt <-> BLOOD_VERSION exact agreement."""
    assert BLOOD_VERSION_PATH.is_file(), f"Missing {BLOOD_VERSION_PATH}"
    assert SHA256SUMS_PATH.is_file(), f"Missing {SHA256SUMS_PATH}"
    assert LOCKFILE_PATH.is_file(), f"Missing {LOCKFILE_PATH}"

    version_text = BLOOD_VERSION_PATH.read_text(encoding="utf-8").strip()
    assert version_text == "0.0.23"

    sums = parse_sha256sums(SHA256SUMS_PATH.read_text(encoding="utf-8"))
    lock = json.loads(LOCKFILE_PATH.read_text(encoding="utf-8"))

    assert lock["version"] == version_text
    assert lock["tag"] == f"v{version_text}"

    expected_platforms = ("linux-x86_64", "linux-arm64", "macos-arm64", "windows-x86_64")
    assert isinstance(lock["platforms"], dict)
    for plat in expected_platforms:
        assert plat in lock["platforms"], f"Missing required platform {plat}"

    for plat in expected_platforms:
        entry = lock["platforms"][plat]
        archive = entry["archive"]
        assert version_text in archive
        assert archive in sums, f"{archive} missing from SHA256SUMS.txt"
        assert entry["sha256"] == sums[archive], f"SHA-256 mismatch for {plat}"
        assert entry["url"].startswith("https://")
        assert entry["url"].endswith(f"/{archive}")
        assert entry["size_bytes"] > 0

    expected_metadata = ("UPGRADE.md", "api-diff.txt", "api-sigs.tar.gz")
    release_meta = lock["release_metadata"]
    for meta_name in expected_metadata:
        assert meta_name in release_meta, f"{meta_name} missing from release_metadata"
        assert meta_name in sums, f"{meta_name} missing from SHA256SUMS.txt"
        assert release_meta[meta_name]["sha256"] == sums[meta_name], (
            f"SHA-256 mismatch for release metadata {meta_name}"
        )


# ---------------------------------------------------------------------------
# 2. Real SHA-256 verification + offline install round-trip + 1-byte tamper
# ---------------------------------------------------------------------------


def test_verify_archive_pass_and_tamper_rejection(tmp_path: Path) -> None:
    """verify-archive passes on intact archive and fails closed on 1-byte tamper."""
    archive = make_synthetic_windows_zip(tmp_path / "blood-0.0.23-windows-x86_64.zip")
    lock_path, sums_path = write_synthetic_lock_and_sums(
        tmp_path,
        platform_key="windows-x86_64",
        archive_name=archive.name,
        archive_path=archive,
        binary_relpath="bin/blood.exe",
        std_store_relpath="share/blood/std-store",
    )

    ok_res = run_cli(
        "verify-archive",
        "--archive",
        str(archive),
        "--platform",
        "windows-x86_64",
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert ok_res.returncode == 0, f"verify-archive failed: {ok_res.stdout}\n{ok_res.stderr}"
    payload = json.loads(ok_res.stdout)
    assert payload.get("ok") is True or payload.get("verified") is True

    # Flip 1 byte in the archive
    raw = bytearray(archive.read_bytes())
    raw[-1] ^= 0x01
    tampered = tmp_path / "blood-0.0.23-windows-x86_64-tampered.zip"
    tampered.write_bytes(bytes(raw))

    bad_res = run_cli(
        "verify-archive",
        "--archive",
        str(tampered),
        "--platform",
        "windows-x86_64",
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert bad_res.returncode != 0, "1-byte tampered archive must fail closed"


def test_offline_install_windows_zip_roundtrip_and_tamper(tmp_path: Path) -> None:
    """Offline install --archive works for Windows .zip layout and rejects 1-byte tamper before extraction."""
    archive = make_synthetic_windows_zip(tmp_path / "blood-0.0.23-windows-x86_64.zip")
    lock_path, sums_path = write_synthetic_lock_and_sums(
        tmp_path,
        platform_key="windows-x86_64",
        archive_name=archive.name,
        archive_path=archive,
        binary_relpath="bin/blood.exe",
        std_store_relpath="share/blood/std-store",
    )

    dest = tmp_path / "installed-win"
    res = run_cli(
        "install",
        "--platform",
        "windows-x86_64",
        "--archive",
        str(archive),
        "--dest",
        str(dest),
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert res.returncode == 0, f"install failed: {res.stdout}\n{res.stderr}"
    assert (dest / "bin" / "blood.exe").is_file()
    assert (dest / "share" / "blood" / "std-store" / "sysroot.k2").is_file()

    # 1-byte tamper must fail closed BEFORE extraction
    raw = bytearray(archive.read_bytes())
    raw[0] ^= 0xFF
    tampered = tmp_path / "tampered.zip"
    tampered.write_bytes(bytes(raw))

    tamper_dest = tmp_path / "installed-win-tampered"
    bad_res = run_cli(
        "install",
        "--platform",
        "windows-x86_64",
        "--archive",
        str(tampered),
        "--dest",
        str(tamper_dest),
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert bad_res.returncode != 0, "Tampered zip install must fail closed"
    assert not (tamper_dest / "bin" / "blood.exe").exists()


def test_offline_install_posix_targz_roundtrip_and_executable_bit(tmp_path: Path) -> None:
    """Offline install --archive works for POSIX .tar.gz layout and sets executable bit on POSIX."""
    archive = make_synthetic_posix_targz(tmp_path / "blood-0.0.23-linux-x86_64.tar.gz")
    lock_path, sums_path = write_synthetic_lock_and_sums(
        tmp_path,
        platform_key="linux-x86_64",
        archive_name=archive.name,
        archive_path=archive,
        binary_relpath="blood",
        std_store_relpath="std-store",
    )

    dest = tmp_path / "installed-linux"
    res = run_cli(
        "install",
        "--platform",
        "linux-x86_64",
        "--archive",
        str(archive),
        "--dest",
        str(dest),
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert res.returncode == 0, f"install failed: {res.stdout}\n{res.stderr}"
    blood_bin = dest / "blood"
    assert blood_bin.is_file()
    assert (dest / "std-store" / "sysroot.k2").is_file()
    if os.name != "nt":
        mode = blood_bin.stat().st_mode
        assert mode & stat.S_IXUSR, "Installed POSIX blood binary must be executable"


# ---------------------------------------------------------------------------
# 3. ZipSlip and TarSlip path traversal / symlink rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("malicious_member", ["../../evil.txt", "/tmp/evil.txt"])
def test_zipslip_rejection(tmp_path: Path, malicious_member: str) -> None:
    """ZipSlip relative traversal and absolute paths must fail closed and not write outside --dest."""
    archive = tmp_path / "zipslip.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("bin/blood.exe", b"MZ")
        zf.writestr("share/blood/std-store/sysroot.k2", b"k2")
        zf.writestr(malicious_member, b"pwned")

    lock_path, sums_path = write_synthetic_lock_and_sums(
        tmp_path,
        platform_key="windows-x86_64",
        archive_name=archive.name,
        archive_path=archive,
        binary_relpath="bin/blood.exe",
        std_store_relpath="share/blood/std-store",
    )

    dest = tmp_path / "sandbox" / "dest"
    res = run_cli(
        "install",
        "--platform",
        "windows-x86_64",
        "--archive",
        str(archive),
        "--dest",
        str(dest),
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert res.returncode != 0, f"ZipSlip member {malicious_member!r} must be rejected"
    assert not (tmp_path / "evil.txt").exists()
    assert not dest.exists()


@pytest.mark.parametrize("mode", ["traversal", "symlink"])
def test_tarslip_and_symlink_rejection(tmp_path: Path, mode: str) -> None:
    """TarSlip ../evil.txt and symlink members must fail closed and not write outside --dest."""
    archive = tmp_path / f"tarslip-{mode}.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        bdata = b"#!/bin/sh\n"
        ti_bin = tarfile.TarInfo(name="blood")
        ti_bin.size = len(bdata)
        tf.addfile(ti_bin, io.BytesIO(bdata))

        sdata = b"k2"
        ti_sys = tarfile.TarInfo(name="std-store/sysroot.k2")
        ti_sys.size = len(sdata)
        tf.addfile(ti_sys, io.BytesIO(sdata))

        if mode == "traversal":
            edata = b"pwned"
            ti_evil = tarfile.TarInfo(name="../evil.txt")
            ti_evil.size = len(edata)
            tf.addfile(ti_evil, io.BytesIO(edata))
        else:
            ti_sym = tarfile.TarInfo(name="evil-link")
            ti_sym.type = tarfile.SYMTYPE
            ti_sym.linkname = "/etc/passwd"
            tf.addfile(ti_sym)

    lock_path, sums_path = write_synthetic_lock_and_sums(
        tmp_path,
        platform_key="linux-x86_64",
        archive_name=archive.name,
        archive_path=archive,
        binary_relpath="blood",
        std_store_relpath="std-store",
    )

    dest = tmp_path / "sandbox" / "dest"
    res = run_cli(
        "install",
        "--platform",
        "linux-x86_64",
        "--archive",
        str(archive),
        "--dest",
        str(dest),
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert res.returncode != 0, f"TarSlip ({mode}) must be rejected"
    assert not (tmp_path / "sandbox" / "evil.txt").exists()
    assert not dest.exists()


# ---------------------------------------------------------------------------
# 4. resolve_isolated_db per-worker isolation and traversal rejection
# ---------------------------------------------------------------------------


def test_resolve_isolated_db_isolation_and_rejection(tmp_path: Path) -> None:
    """resolve_isolated_db gives distinct paths per worker and rejects traversal/empty slots."""
    mod = load_bootstrap_module()
    db_a = mod.resolve_isolated_db("worker-alpha", base_dir=tmp_path)
    db_b = mod.resolve_isolated_db("worker-beta", base_dir=tmp_path)

    assert isinstance(db_a, Path)
    assert isinstance(db_b, Path)
    assert db_a != db_b
    assert db_a.resolve().parent == tmp_path.resolve()
    assert db_b.resolve().parent == tmp_path.resolve()

    for bad_slot in ("../escape", "a/b", r"a\b", "", "   ", ".."):
        with pytest.raises(ValueError):
            mod.resolve_isolated_db(bad_slot, base_dir=tmp_path)


# ---------------------------------------------------------------------------
# 5. Real preflight execution
# ---------------------------------------------------------------------------


def test_preflight_platform_checks_and_live_blood(tmp_path: Path) -> None:
    """Preflight exercises VCRUNTIME140.dll + Clang 16+ and live blood --version/check without blood doctor."""
    mod = load_bootstrap_module()

    # Verify bootstrap_blood.py never invokes `blood doctor` as a command
    src = BOOTSTRAP.read_text(encoding="utf-8")
    assert '["blood", "doctor"]' not in src
    assert "'blood', 'doctor'" not in src

    blood_bin = os.environ.get("BLOOD_BIN") or shutil.which("blood")
    db_dir = tmp_path / "preflight-db"

    args = [
        "preflight",
        "--workspace",
        str(NATIVE_ROOT),
        "--db-dir",
        str(db_dir),
        "--json",
    ]
    if blood_bin:
        args.extend(["--blood-bin", blood_bin])

    res = run_cli(*args)
    payload = json.loads(res.stdout) if res.stdout.strip() else {}

    # Check VCRUNTIME140.dll status by platform
    checks = payload.get("checks", payload)
    vcruntime = checks.get("vcruntime", {})
    if platform.system() == "Windows":
        assert vcruntime.get("ok") is True or vcruntime.get("status") == "ok", (
            f"Expected VCRUNTIME140.dll check to pass on Windows, got: {payload}"
        )
    else:
        assert vcruntime.get("status") == "not_applicable", (
            f"Expected vcruntime not_applicable on non-Windows, got: {payload}"
        )

    # Clang check must be present and exercised
    assert "clang" in checks, f"Clang check missing from preflight output: {payload}"

    # If a real blood binary is available on this machine, assert full preflight pass
    if blood_bin and Path(blood_bin).is_file():
        assert res.returncode == 0, f"Live preflight failed: {res.stdout}\n{res.stderr}"
        serialized = json.dumps(payload)
        assert "0.0.23" in serialized, f"Expected pinned version 0.0.23 in preflight: {payload}"
        assert "doctor" not in serialized.lower() or "never" in serialized.lower()


def test_preflight_runs_pkg_fetch_before_check_and_handles_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_preflight fetches package.lock (without --db) in workspace or parent before blood check."""
    mod = load_bootstrap_module()

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir(exist_ok=True)

    fake_blood_py = fake_bin / "fake_blood.py"
    fake_blood_py.write_text(
        "import json, os, sys\n"
        "log_path = os.environ.get('FAKE_BLOOD_LOG')\n"
        "argv = sys.argv[1:]\n"
        "if log_path:\n"
        "    with open(log_path, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps({'argv': argv, 'cwd': os.getcwd()}) + '\\n')\n"
        "fetch_rc = int(os.environ.get('FAKE_BLOOD_FETCH_RC', '0'))\n"
        "if argv == ['--version']:\n"
        "    sys.stdout.write('blood 0.0.23\\n')\n"
        "    raise SystemExit(0)\n"
        "if argv[:2] == ['pkg', 'fetch']:\n"
        "    if fetch_rc == 0:\n"
        "        sys.stdout.write('pkg: 2 verified dependencies\\n')\n"
        "    else:\n"
        "        sys.stderr.write('fetch failed\\n')\n"
        "    raise SystemExit(fetch_rc)\n"
        "if argv and argv[0] == 'check':\n"
        "    sys.stdout.write('ok: check\\n')\n"
        "    raise SystemExit(0)\n"
        "sys.stderr.write(f'unexpected argv: {argv!r}\\n')\n"
        "raise SystemExit(99)\n",
        encoding="utf-8",
    )

    if os.name == "nt":
        fake_clang = fake_bin / "clang.cmd"
        fake_clang.write_bytes(b"@echo off\r\necho clang version 20.0.0\r\n")
        fake_blood = fake_bin / "blood.cmd"
        fake_blood.write_bytes(
            f'@echo off\r\n"{sys.executable}" -B "{fake_blood_py}" %*\r\n'.encode("utf-8")
        )
    else:
        fake_clang = fake_bin / "clang"
        fake_clang.write_bytes(b'#!/bin/sh\nprintf "clang version 20.0.0\\n"\n')
        fake_clang.chmod(fake_clang.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        fake_blood = fake_bin / "blood"
        fake_blood.write_bytes(
            f'#!/bin/sh\nexec "{sys.executable}" -B "{fake_blood_py}" "$@"\n'.encode("utf-8")
        )
        fake_blood.chmod(fake_blood.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    def _norm_path(p: str | Path) -> str:
        return os.path.normcase(str(Path(p).resolve()))

    def _run_case(
        case_name: str,
        *,
        lock_location: str,  # "none" | "workspace" | "parent"
        fetch_rc: int = 0,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        ws_root = tmp_path / case_name
        member = ws_root / "cli"
        member.mkdir(parents=True, exist_ok=True)
        if lock_location == "workspace":
            (ws_root / "package.lock").write_text("Lock { deps: [] }\n", encoding="utf-8")
            target_ws = ws_root
        elif lock_location == "parent":
            (ws_root / "package.lock").write_text("Lock { deps: [] }\n", encoding="utf-8")
            target_ws = member
        else:
            target_ws = member

        log_file = tmp_path / f"{case_name}.jsonl"
        monkeypatch.setenv("FAKE_BLOOD_LOG", str(log_file))
        monkeypatch.setenv("FAKE_BLOOD_FETCH_RC", str(fetch_rc))

        result = mod.run_preflight(
            blood_bin=str(fake_blood),
            workspace=target_ws,
            db_dir=tmp_path / f"{case_name}-db",
        )
        calls = [
            json.loads(line)
            for line in log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return result, calls

    # Case 1: package.lock in workspace root
    res_ws, calls_ws = _run_case("ws_lock", lock_location="workspace")
    assert res_ws["ok"] is True
    assert len(calls_ws) == 3
    assert calls_ws[1]["argv"] == ["pkg", "fetch"]
    assert "--db" not in calls_ws[1]["argv"]
    assert _norm_path(calls_ws[1]["cwd"]) == _norm_path(tmp_path / "ws_lock")
    assert calls_ws[2]["argv"][0] == "check"
    assert "--db" in calls_ws[2]["argv"]
    assert _norm_path(res_ws["checks"]["blood_check"]["pkg_fetch_cwd"]) == _norm_path(tmp_path / "ws_lock")

    # Case 2: package.lock in parent dir (workspace member)
    res_par, calls_par = _run_case("parent_lock", lock_location="parent")
    assert res_par["ok"] is True
    assert len(calls_par) == 3
    assert calls_par[1]["argv"] == ["pkg", "fetch"]
    assert "--db" not in calls_par[1]["argv"]
    assert _norm_path(calls_par[1]["cwd"]) == _norm_path(tmp_path / "parent_lock")
    assert _norm_path(calls_par[2]["cwd"]) == _norm_path(tmp_path / "parent_lock" / "cli")

    # Case 3: pkg fetch failure aborts preflight before blood check
    res_fail, calls_fail = _run_case("fetch_fail", lock_location="workspace", fetch_rc=1)
    assert res_fail["ok"] is False
    assert len(calls_fail) == 2
    assert res_fail["checks"]["blood_check"]["status"] == "fail"
    assert res_fail["checks"]["blood_check"]["stage"] == "pkg_fetch"
    assert "fetch failed" in res_fail["checks"]["blood_check"]["stderr"]

    # Case 4: no package.lock skips pkg fetch
    res_none, calls_none = _run_case("no_lock", lock_location="none")
    assert res_none["ok"] is True
    assert len(calls_none) == 2
    assert calls_none[1]["argv"][0] == "check"


def test_live_blood_check_and_test_on_real_workspace(tmp_path: Path) -> None:
    """When BLOOD_BIN or blood on PATH is available, blood check and blood test exit 0 on fractalpus-native/."""
    blood_bin = os.environ.get("BLOOD_BIN") or shutil.which("blood")
    if not blood_bin or not Path(blood_bin).is_file():
        pytest.skip("BLOOD_BIN not set and blood not found on PATH")

    db_dir = tmp_path / "live-blood-db"

    check_res = subprocess.run(
        [blood_bin, "check", "--db", str(db_dir)],
        capture_output=True,
        text=True,
        cwd=str(NATIVE_ROOT),
        check=False,
    )
    assert check_res.returncode == 0, (
        f"blood check --db {db_dir} failed (exit {check_res.returncode}):\n"
        f"stdout: {check_res.stdout}\nstderr: {check_res.stderr}"
    )

    test_res = subprocess.run(
        [blood_bin, "test", "--db", str(db_dir)],
        capture_output=True,
        text=True,
        cwd=str(NATIVE_ROOT),
        check=False,
    )
    assert test_res.returncode == 0, (
        f"blood test --db {db_dir} failed (exit {test_res.returncode}):\n"
        f"stdout: {test_res.stdout}\nstderr: {test_res.stderr}"
    )


# ---------------------------------------------------------------------------
# 6. Real hazard-scan behavioral tests
# ---------------------------------------------------------------------------


def _write_clean_workspace(root: Path) -> None:
    (root / "kernel" / "src").mkdir(parents=True, exist_ok=True)
    (root / "cli" / "src").mkdir(parents=True, exist_ok=True)
    (root / "bus_comms" / "src").mkdir(parents=True, exist_ok=True)

    (root / "kernel" / "package.blood").write_text(
        'Package {\n  name: "kernel",\n  version: "0.1.0",\n  caps: [],\n}\n',
        encoding="utf-8",
    )
    (root / "kernel" / "src" / "main.blood").write_text(
        "fn main() -> Int { 0 }\n",
        encoding="utf-8",
    )
    (root / "cli" / "src" / "main.blood").write_text(
        "import std.SecureMap\n"
        "// blood-hazard-allow: unseeded-map: bounded static lookup table\n"
        "let m = std.Map.new()\n",
        encoding="utf-8",
    )
    (root / "bus_comms" / "src" / "net.blood").write_text(
        "fn ping() -> Int { 1 }\n",
        encoding="utf-8",
    )


def test_hazard_scan_passes_clean_and_real_repo(tmp_path: Path) -> None:
    """hazard-scan exits 0 on clean synthetic workspace and on real fractalpus-native + blood-ci.yml."""
    clean_root = tmp_path / "clean"
    _write_clean_workspace(clean_root)

    res_clean = run_cli("hazard-scan", "--root", str(clean_root), "--json")
    assert res_clean.returncode == 0, f"Clean workspace failed hazard-scan: {res_clean.stdout}\n{res_clean.stderr}"

    res_real = run_cli(
        "hazard-scan",
        "--root",
        str(NATIVE_ROOT),
        "--workflow",
        str(WORKFLOW_PATH),
        "--json",
    )
    assert res_real.returncode == 0, f"Real repo failed hazard-scan: {res_real.stdout}\n{res_real.stderr}"


@pytest.mark.parametrize(
    ("case_name", "rel_path", "bad_content", "is_workflow"),
    [
        ("std_unsafe_in_kernel", "kernel/src/main.blood", "import std.Unsafe\nfn main() {}\n", False),
        ("unseeded_map_in_cli", "cli/src/main.blood", "let m = std.Map.new()\n", False),
        ("crypto_in_bus_comms", "bus_comms/src/net.blood", "import std.crypto\nfn hash() {}\n", False),
        ("tls_in_bus_comms", "bus_comms/src/net.blood", 'import pkg/tls\nfn connect() {}\n', False),
        (
            "missing_caps_in_kernel",
            "kernel/package.blood",
            'Package {\n  name: "kernel",\n  version: "0.1.0",\n}\n',
            False,
        ),
        (
            "forbidden_blood_doctor_in_workflow",
            "bad-ci.yml",
            "jobs:\n  test:\n    steps:\n      - run: blood doctor\n",
            True,
        ),
    ],
)
def test_hazard_scan_fails_closed_on_hazards(
    tmp_path: Path,
    case_name: str,
    rel_path: str,
    bad_content: str,
    is_workflow: bool,
) -> None:
    """hazard-scan exits 1 with structured JSON findings on each forbidden hazard."""
    ws = tmp_path / case_name
    _write_clean_workspace(ws)

    target = ws / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(bad_content, encoding="utf-8")

    args = ["hazard-scan", "--root", str(ws), "--json"]
    if is_workflow:
        args.extend(["--workflow", str(target)])

    res = run_cli(*args)
    assert res.returncode == 1, f"Expected exit 1 for {case_name}, got {res.returncode}: {res.stdout}"
    payload = json.loads(res.stdout)
    findings = payload.get("findings", [])
    assert len(findings) >= 1, f"Expected >=1 finding for {case_name}, got: {payload}"


@pytest.mark.parametrize(
    ("case_name", "rel_path", "bad_line"),
    [
        (
            "std_unsafe_after_url_literal",
            "kernel/src/main.blood",
            'let url = "https://example.com"; let u = std.Unsafe.ptr()\n',
        ),
        (
            "std_map_after_url_literal",
            "cli/src/main.blood",
            'let url = "https://example.com"; let m = std.Map.new()\n',
        ),
    ],
)
def test_hazard_scan_catches_hazard_after_url_string_literal(
    tmp_path: Path,
    case_name: str,
    rel_path: str,
    bad_line: str,
) -> None:
    """Hazard tokens after a URL string literal containing '//' must still be caught by hazard-scan."""
    ws = tmp_path / case_name
    _write_clean_workspace(ws)

    target = ws / rel_path
    target.write_text(bad_line, encoding="utf-8")

    res = run_cli("hazard-scan", "--root", str(ws), "--json")
    assert res.returncode == 1, (
        f"Expected exit 1 for {case_name} (URL literal '//' must not mask trailing hazard), "
        f"got {res.returncode}: {res.stdout}\n{res.stderr}"
    )
    payload = json.loads(res.stdout)
    findings = payload.get("findings", [])
    assert len(findings) >= 1, f"Expected >=1 finding for {case_name}, got: {payload}"


# ---------------------------------------------------------------------------
# 7. Real upgrade-diff behavioral test
# ---------------------------------------------------------------------------


def test_upgrade_diff_generates_summary_and_migration_guide(tmp_path: Path) -> None:
    """upgrade-diff parses api-diff.txt, finds impacted symbols, and writes api-diff.txt + UPGRADE.md."""
    diff_file = tmp_path / "upstream-api-diff.txt"
    diff_file.write_text(
        "# api-diff: 0.0.23 -> 0.0.24\n"
        "## Removed\n"
        "- fn old_helper()\n"
        "## Changed\n"
        "- struct Config\n",
        encoding="utf-8",
    )

    src_root = tmp_path / "src-ws"
    (src_root / "cli" / "src").mkdir(parents=True, exist_ok=True)
    (src_root / "cli" / "src" / "app.blood").write_text(
        "fn run(cfg: Config) -> Int {\n  old_helper()\n}\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "upgrade-out"
    res = run_cli(
        "upgrade-diff",
        "--diff-file",
        str(diff_file),
        "--source-root",
        str(src_root),
        "--out-dir",
        str(out_dir),
        "--json",
    )
    assert res.returncode == 0, f"upgrade-diff failed: {res.stdout}\n{res.stderr}"

    summary_path = out_dir / "api-diff.txt"
    guide_path = out_dir / "UPGRADE.md"
    assert summary_path.is_file(), "Missing generated api-diff.txt summary"
    assert guide_path.is_file(), "Missing generated UPGRADE.md migration guide"

    summary_text = summary_path.read_text(encoding="utf-8")
    guide_text = guide_path.read_text(encoding="utf-8")

    assert "old_helper" in summary_text or "old_helper" in guide_text
    assert "Config" in summary_text or "Config" in guide_text
    assert "blood rewrite" in guide_text
    assert "blood pkg update" in guide_text


# ---------------------------------------------------------------------------
# 8. .github/workflows/blood-ci.yml behavioral validation
# ---------------------------------------------------------------------------


def test_blood_ci_workflow_structure_and_guards() -> None:
    """Validate .github/workflows/blood-ci.yml triggers, 3-OS matrix, bootstrap steps, and zero blood doctor."""
    assert WORKFLOW_PATH.is_file(), f"Missing workflow: {WORKFLOW_PATH}"
    text = WORKFLOW_PATH.read_text(encoding="utf-8")

    # Zero real `blood doctor` invocations
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert not re.search(r"\bblood(?:\.exe)?\s+doctor\b", stripped), (
            f"Forbidden blood doctor invocation in workflow: {line!r}"
        )

    # Required commands/flags
    required_commands = (
        r'bootstrap_blood\.py["\']?,\s*["\']install["\']|bootstrap_blood\.py\s+install',
        r"bootstrap_blood\.py\s+preflight",
        r"bootstrap_blood\.py\s+hazard-scan",
        r"bootstrap_blood\.py\s+cache-prune",
        r"--db\b",
    )
    for pattern in required_commands:
        assert re.search(pattern, text), f"Workflow missing required command pattern: {pattern!r}"

    # 3-OS matrix
    for runner in ("ubuntu-latest", "macos-latest", "windows-latest"):
        assert re.search(re.escape(runner), text), f"Missing runner {runner} in blood-ci.yml"

    # Parse YAML if PyYAML is available
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        yaml = None

    if yaml is not None:
        doc = yaml.safe_load(text)
        assert isinstance(doc, dict)
        assert doc.get("name") == "Blood Native CI"
        triggers = doc.get("on") or doc.get(True)  # PyYAML 1.1 parses bare `on:` as True
        assert isinstance(triggers, dict)
        required_triggers = ("pull_request", "push", "workflow_dispatch")
        missing_triggers = [name for name in required_triggers if name not in triggers]
        assert not missing_triggers, f"Missing required workflow triggers: {missing_triggers}"
        assert doc.get("permissions") == {"contents": "read"}
        jobs = doc.get("jobs", {})
        assert isinstance(jobs, dict) and jobs, "Workflow must define at least one job"
        matrix_jobs = [
            job for job in jobs.values()
            if isinstance(job, dict)
            and isinstance(job.get("strategy", {}).get("matrix", {}).get("include"), list)
        ]
        assert matrix_jobs, "Workflow must define a matrix job with strategy.matrix.include"
        matrix_include = matrix_jobs[0]["strategy"]["matrix"]["include"]
        runners = {item["os"] for item in matrix_include if isinstance(item, dict) and "os" in item}
        assert {"ubuntu-latest", "macos-latest", "windows-latest"}.issubset(runners)
