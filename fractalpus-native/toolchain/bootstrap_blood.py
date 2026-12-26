#!/usr/bin/env python3
"""Blood toolchain bootstrapper, verifier, preflight, hazard scanner, and upgrade helper.

Pure Python 3.10+ stdlib only (zero external dependencies, cross-OS, `python -I`/`-B` safe).
"""

from __future__ import annotations

import argparse
import ast
import ctypes
import hashlib
import hmac
import json
import ntpath
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

TOOLCHAIN_DIR = Path(__file__).resolve().parent
DEFAULT_LOCKFILE = TOOLCHAIN_DIR / "toolchain.lock.json"
DEFAULT_CHECKSUMS = TOOLCHAIN_DIR / "SHA256SUMS.txt"
DEFAULT_VERSION_FILE = TOOLCHAIN_DIR / "BLOOD_VERSION"

SUPPORTED_PLATFORMS = (
    "linux-x86_64",
    "linux-arm64",
    "macos-arm64",
    "windows-x86_64",
)

NON_FFI_CRATES = frozenset({"kernel", "hooks", "bus_comms", "autopilot", "cli"})
UNAUDITED_CRYPTO_CRATES = frozenset({"tls", "merkle", "jwt", "bls", "kzg", "secp256k1"})
SAFE_SLOT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
CLANG_VERSION_RE = re.compile(r"clang version\s+(\d+)\.(\d+)(?:\.(\d+))?", re.IGNORECASE)
UNSEEDED_MAP_RE = re.compile(r"\bstd\.(?:Map|Set|OrderedMap)\b")
ALLOW_UNSEEDED_RE = re.compile(r"//\s*blood-hazard-allow:\s*unseeded-map(?:\s*:\s*|\s+)(.+)$")
UNAUDITED_CRYPTO_IMPORT_RE = re.compile(
    r"(?:\bstd\.crypto\b(?!\.SipKey\b)|\bpkg/(?:tls|merkle|jwt|bls|kzg|secp256k1)\b)"
)
UNAUDITED_CRYPTO_DEP_RE = re.compile(
    r"""Dep\s*\{[^}]*\bname\s*:\s*["'](tls|merkle|jwt|bls|kzg|secp256k1)["']""",
    re.DOTALL,
)
CAPS_EMPTY_RE = re.compile(r"\bcaps\s*:\s*\[\s*\]")
BLOOD_DOCTOR_CMD_RE = re.compile(
    r"""(?:\bblood(?:\.exe)?|["']?\$\{?BLOOD_BIN\}?["']?|["']?\$\{\{\s*env\.BLOOD_BIN\s*\}\}["']?)\s+doctor\b""",
    re.IGNORECASE,
)


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        status = "OK" if payload.get("ok") else "FAIL"
        cmd = payload.get("command", "bootstrap_blood")
        msg = payload.get("message") or payload.get("error") or ""
        print(f"[{status}] {cmd}: {msg}".rstrip(": "))


def detect_platform() -> str:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()

    if machine in ("x86_64", "amd64", "x64"):
        arch = "x86_64"
    elif machine in ("aarch64", "arm64"):
        arch = "arm64"
    else:
        raise ValueError(f"Unsupported CPU architecture: {platform.machine()}")

    if sys_name == "linux":
        plat = f"linux-{arch}"
    elif sys_name == "darwin":
        plat = f"macos-{arch}"
    elif sys_name == "windows":
        plat = f"windows-{arch}"
    else:
        raise ValueError(f"Unsupported operating system: {platform.system()}")

    if plat not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Unsupported Blood platform: {plat}")
    return plat


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def load_lockfile(lockfile_path: Path) -> dict[str, Any]:
    if not lockfile_path.is_file():
        raise FileNotFoundError(f"Lockfile not found: {lockfile_path}")
    data = json.loads(lockfile_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "platforms" not in data:
        raise ValueError(f"Invalid lockfile structure: {lockfile_path}")
    return data


def parse_checksums(checksums_path: Path) -> dict[str, str]:
    if not checksums_path.is_file():
        raise FileNotFoundError(f"Checksums file not found: {checksums_path}")
    entries: dict[str, str] = {}
    for lineno, raw in enumerate(checksums_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise ValueError(f"Malformed checksum line {lineno} in {checksums_path}")
        digest = parts[0].strip().lower()
        filename = parts[1].strip()
        if filename.startswith("*"):
            filename = filename[1:]
        if not SHA256_HEX_RE.match(digest):
            raise ValueError(f"Invalid SHA-256 hex on line {lineno} in {checksums_path}")
        entries[filename] = digest
    return entries


def read_pinned_version(
    version_file: Path = DEFAULT_VERSION_FILE,
    lockfile_path: Path = DEFAULT_LOCKFILE,
) -> str:
    if version_file.is_file():
        ver = version_file.read_text(encoding="utf-8").strip()
        if ver:
            return ver
    if lockfile_path.is_file():
        data = load_lockfile(lockfile_path)
        ver = str(data.get("version", "")).strip()
        if ver:
            return ver
    return "0.0.23"


def verify_archive(
    archive_path: Path,
    platform_name: str | None = None,
    lockfile_path: Path = DEFAULT_LOCKFILE,
    checksums_path: Path = DEFAULT_CHECKSUMS,
) -> dict[str, Any]:
    plat = platform_name or detect_platform()
    result: dict[str, Any] = {
        "command": "verify-archive",
        "ok": False,
        "platform": plat,
        "archive": str(archive_path),
        "lockfile": str(lockfile_path),
        "checksums": str(checksums_path),
    }

    if not archive_path.is_file():
        result["error"] = f"Archive file not found: {archive_path}"
        return result

    try:
        lock_data = load_lockfile(lockfile_path)
        checksums = parse_checksums(checksums_path)
    except Exception as exc:
        result["error"] = str(exc)
        return result

    platforms = lock_data.get("platforms", {})
    if plat not in platforms:
        result["error"] = f"Platform '{plat}' not found in lockfile"
        return result

    plat_entry = platforms[plat]
    expected_name = str(plat_entry.get("archive", "")).strip()
    lock_sha = str(plat_entry.get("sha256", "")).strip().lower()
    if not expected_name or not SHA256_HEX_RE.match(lock_sha):
        result["error"] = f"Lockfile entry for '{plat}' is missing valid archive/sha256"
        return result

    if expected_name not in checksums:
        result["error"] = f"Archive '{expected_name}' not found in checksums file"
        return result

    sums_sha = checksums[expected_name]
    actual_sha = compute_sha256(archive_path)

    result.update(
        {
            "expected_archive_name": expected_name,
            "lockfile_sha256": lock_sha,
            "checksums_sha256": sums_sha,
            "actual_sha256": actual_sha,
        }
    )

    if not hmac.compare_digest(lock_sha, sums_sha):
        result["error"] = (
            f"Lockfile SHA-256 ({lock_sha}) disagrees with SHA256SUMS.txt ({sums_sha}) "
            f"for {expected_name}"
        )
        return result

    if not hmac.compare_digest(actual_sha, lock_sha):
        result["error"] = (
            f"SHA-256 mismatch for {archive_path.name}: expected {lock_sha}, got {actual_sha}"
        )
        return result

    result["ok"] = True
    result["message"] = f"Verified {archive_path.name} ({actual_sha})"
    return result


def _validate_archive_member_path(member_name: str, stage_dir: Path) -> Path:
    if not member_name or "\x00" in member_name:
        raise ValueError(f"Unsafe archive member name: {member_name!r}")

    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("~"):
        raise ValueError(f"Path traversal rejected (absolute path): {member_name!r}")

    drive, _ = ntpath.splitdrive(member_name)
    if drive:
        raise ValueError(f"Path traversal rejected (drive letter): {member_name!r}")

    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"Path traversal rejected ('..' segment): {member_name!r}")

    stage_resolved = stage_dir.resolve()
    target = (stage_resolved / Path(*parts)).resolve() if parts else stage_resolved
    try:
        target.relative_to(stage_resolved)
    except ValueError as exc:
        raise ValueError(f"Path traversal rejected (escapes staging dir): {member_name!r}") from exc
    return target


def _extract_zip_safely(archive_path: Path, stage_dir: Path) -> None:
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            mode = info.external_attr >> 16
            if mode:
                if (
                    stat.S_ISLNK(mode)
                    or stat.S_ISFIFO(mode)
                    or stat.S_ISCHR(mode)
                    or stat.S_ISBLK(mode)
                    or stat.S_ISSOCK(mode)
                ):
                    raise ValueError(f"Rejected special/symlink zip entry: {info.filename!r}")

            target = _validate_archive_member_path(info.filename, stage_dir)
            if info.is_dir() or info.filename.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)


def _extract_tar_safely(archive_path: Path, stage_dir: Path) -> None:
    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            if (
                member.issym()
                or member.islnk()
                or member.isfifo()
                or member.ischr()
                or member.isblk()
                or member.isdev()
            ):
                raise ValueError(f"Rejected symlink/hardlink/special tar entry: {member.name!r}")
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Rejected unsupported tar entry type: {member.name!r}")

            target = _validate_archive_member_path(member.name, stage_dir)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                raise ValueError(f"Unable to read tar member: {member.name!r}")
            with src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)


def _download_archive(url: str, dest_file: Path, repo: str, tag: str, archive_name: str) -> None:
    if not url.startswith("https://"):
        raise ValueError(f"Refusing non-HTTPS download URL: {url}")

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "fractalpus-blood-bootstrap/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp, dest_file.open("wb") as out:
            shutil.copyfileobj(resp, out)
        return
    except (urllib.error.URLError, TimeoutError, OSError) as urllib_err:
        gh_bin = shutil.which("gh")
        if not gh_bin or not repo or not tag:
            raise RuntimeError(f"HTTPS download failed: {urllib_err}") from urllib_err
        proc = subprocess.run(
            [
                gh_bin,
                "release",
                "download",
                tag,
                "--repo",
                repo,
                "--pattern",
                archive_name,
                "--dir",
                str(dest_file.parent),
                "--clobber",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not dest_file.is_file():
            raise RuntimeError(
                f"HTTPS download failed ({urllib_err}) and gh fallback failed: {proc.stderr.strip()}"
            ) from urllib_err


def _validate_extracted_layout(
    stage_dir: Path, binary_relpath: str, std_store_relpath: str
) -> tuple[Path, Path]:
    bin_path = stage_dir / Path(binary_relpath)
    std_store_path = stage_dir / Path(std_store_relpath)

    # Support archives that wrap contents in a single top-level directory.
    if not bin_path.is_file():
        children = [p for p in stage_dir.iterdir()]
        if len(children) == 1 and children[0].is_dir():
            alt_bin = children[0] / Path(binary_relpath)
            alt_std = children[0] / Path(std_store_relpath)
            if alt_bin.is_file() and alt_std.is_dir():
                for item in list(children[0].iterdir()):
                    shutil.move(str(item), str(stage_dir / item.name))
                children[0].rmdir()
                bin_path = stage_dir / Path(binary_relpath)
                std_store_path = stage_dir / Path(std_store_relpath)

    if not bin_path.is_file():
        raise FileNotFoundError(f"Expected Blood binary not found after extraction: {binary_relpath}")

    if os.name != "nt":
        current_mode = bin_path.stat().st_mode
        bin_path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    if not std_store_path.is_dir():
        raise FileNotFoundError(
            f"Expected std-store directory not found after extraction: {std_store_relpath}"
        )

    has_sysroot = (std_store_path / "sysroot.k2").is_file()
    has_k2_std = (std_store_path / "k2-std").is_dir() and any((std_store_path / "k2-std").iterdir())
    if not (has_sysroot or has_k2_std):
        raise ValueError(
            f"std-store at {std_store_relpath} is empty or missing sysroot.k2 / k2-std/"
        )

    return bin_path, std_store_path


def _atomic_replace_dir(stage_dir: Path, dest_dir: Path) -> None:
    backup_dir: Path | None = None
    try:
        if dest_dir.exists():
            backup_dir = Path(
                tempfile.mkdtemp(prefix=".blood-backup-", dir=str(dest_dir.parent))
            )
            backup_dir.rmdir()
            os.replace(dest_dir, backup_dir)
        os.replace(stage_dir, dest_dir)
    except Exception:
        if backup_dir is not None and backup_dir.exists() and not dest_dir.exists():
            os.replace(backup_dir, dest_dir)
        raise
    else:
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def install_toolchain(
    dest_dir: Path,
    platform_name: str | None = None,
    archive_path: Path | None = None,
    lockfile_path: Path = DEFAULT_LOCKFILE,
    checksums_path: Path = DEFAULT_CHECKSUMS,
) -> dict[str, Any]:
    plat = platform_name or detect_platform()
    result: dict[str, Any] = {
        "command": "install",
        "ok": False,
        "platform": plat,
        "dest": str(dest_dir),
    }

    try:
        lock_data = load_lockfile(lockfile_path)
        plat_entry = lock_data["platforms"][plat]
    except Exception as exc:
        result["error"] = f"Failed to load platform '{plat}' from lockfile: {exc}"
        return result

    archive_name = str(plat_entry.get("archive", ""))
    binary_relpath = str(plat_entry.get("binary_relpath", "blood"))
    std_store_relpath = str(plat_entry.get("std_store_relpath", "std-store"))
    download_url = str(plat_entry.get("url", ""))
    repo = str(lock_data.get("repo", ""))
    tag = str(lock_data.get("tag", ""))

    tmp_download_dir: Path | None = None
    stage_dir: Path | None = None

    try:
        if archive_path is None:
            tmp_download_dir = Path(tempfile.mkdtemp(prefix="blood-dl-"))
            local_archive = tmp_download_dir / archive_name
            _download_archive(download_url, local_archive, repo=repo, tag=tag, archive_name=archive_name)
        else:
            local_archive = archive_path

        verification = verify_archive(
            archive_path=local_archive,
            platform_name=plat,
            lockfile_path=lockfile_path,
            checksums_path=checksums_path,
        )
        result["verification"] = verification
        if not verification.get("ok"):
            result["error"] = verification.get("error", "Archive verification failed")
            return result

        dest_dir = dest_dir.resolve()
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        stage_dir = Path(tempfile.mkdtemp(prefix=".blood-stage-", dir=str(dest_dir.parent)))

        lower_name = local_archive.name.lower()
        if lower_name.endswith(".zip"):
            _extract_zip_safely(local_archive, stage_dir)
        elif lower_name.endswith((".tar.gz", ".tgz", ".tar")):
            _extract_tar_safely(local_archive, stage_dir)
        else:
            raise ValueError(f"Unsupported archive format: {local_archive.name}")

        _validate_extracted_layout(stage_dir, binary_relpath, std_store_relpath)
        _atomic_replace_dir(stage_dir, dest_dir)
        stage_dir = None

        final_bin = dest_dir / Path(binary_relpath)
        final_std = dest_dir / Path(std_store_relpath)
        result.update(
            {
                "ok": True,
                "blood_bin": str(final_bin),
                "std_store": str(final_std),
                "sha256": verification["actual_sha256"],
                "message": f"Installed Blood ({plat}) into {dest_dir}",
            }
        )
        return result
    except Exception as exc:
        result["error"] = str(exc)
        return result
    finally:
        if stage_dir is not None and stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        if tmp_download_dir is not None and tmp_download_dir.exists():
            shutil.rmtree(tmp_download_dir, ignore_errors=True)


def resolve_isolated_db(worker_slot: str, base_dir: Path | str | None = None) -> Path:
    """Resolve a safe, isolated per-worker Blood `--db` directory path."""
    if not isinstance(worker_slot, str) or not worker_slot.strip():
        raise ValueError("worker_slot must be a non-empty string")
    if (
        "/" in worker_slot
        or "\\" in worker_slot
        or ".." in worker_slot
        or "\x00" in worker_slot
        or worker_slot in (".", "..")
        or not SAFE_SLOT_RE.match(worker_slot)
    ):
        raise ValueError(f"Unsafe worker_slot: {worker_slot!r}")

    root = Path(base_dir).resolve() if base_dir is not None else (Path(tempfile.gettempdir()) / "blood-db").resolve()
    candidate = (root / worker_slot).resolve()
    if candidate.parent != root:
        raise ValueError(f"worker_slot escapes base_dir: {worker_slot!r}")
    return candidate


def _check_vcruntime() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"status": "not_applicable", "detail": "VCRUNTIME140.dll check is Windows-only"}

    try:
        ctypes.WinDLL("vcruntime140.dll")
        return {"status": "ok", "detail": "Loaded vcruntime140.dll via WinDLL"}
    except OSError as exc:
        sys_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        dll_path = sys_root / "System32" / "vcruntime140.dll"
        if dll_path.is_file():
            return {"status": "ok", "detail": f"Found {dll_path}"}
        return {"status": "fail", "detail": f"vcruntime140.dll unavailable: {exc}"}


def _check_clang() -> dict[str, Any]:
    clang_bin = shutil.which("clang")
    if not clang_bin and sys.platform == "win32":
        fallback = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "LLVM" / "bin" / "clang.exe"
        if fallback.is_file():
            clang_bin = str(fallback)

    if not clang_bin:
        return {"status": "fail", "detail": "clang not found on PATH (or LLVM default path)"}

    try:
        proc = subprocess.run(
            [clang_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except OSError as exc:
        return {"status": "fail", "clang_bin": clang_bin, "detail": f"Failed to execute clang: {exc}"}

    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    match = CLANG_VERSION_RE.search(output)
    if proc.returncode != 0 or not match:
        return {
            "status": "fail",
            "clang_bin": clang_bin,
            "detail": f"Could not parse clang version: {output.strip()[:200]}",
        }

    major = int(match.group(1))
    version_str = f"{match.group(1)}.{match.group(2)}" + (f".{match.group(3)}" if match.group(3) else "")
    if major < 16:
        return {
            "status": "fail",
            "clang_bin": clang_bin,
            "version": version_str,
            "detail": f"Clang {version_str} is below required minimum 16.0",
        }
    return {
        "status": "ok",
        "clang_bin": clang_bin,
        "version": version_str,
        "detail": f"Clang {version_str} >= 16",
    }


def _resolve_blood_bin(blood_bin: str | None) -> str | None:
    if blood_bin:
        return blood_bin
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        return env_bin
    return shutil.which("blood")


def run_preflight(
    blood_bin: str | None = None,
    workspace: Path | None = None,
    db_dir: Path | None = None,
    worker_slot: str | None = None,
) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    checks["vcruntime"] = _check_vcruntime()
    checks["clang"] = _check_clang()

    resolved_bin = _resolve_blood_bin(blood_bin)
    expected_version = read_pinned_version()
    if not resolved_bin:
        checks["blood_version"] = {
            "status": "fail",
            "expected": expected_version,
            "detail": "blood binary not found (pass --blood-bin, set BLOOD_BIN, or add to PATH)",
        }
        checks["blood_check"] = {"status": "skipped", "detail": "blood binary unavailable"}
    else:
        try:
            ver_proc = subprocess.run(
                [resolved_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            ver_out = ((ver_proc.stdout or "") + " " + (ver_proc.stderr or "")).strip()
            if ver_proc.returncode == 0 and expected_version in ver_out:
                checks["blood_version"] = {
                    "status": "ok",
                    "blood_bin": resolved_bin,
                    "expected": expected_version,
                    "output": ver_out,
                }
            else:
                checks["blood_version"] = {
                    "status": "fail",
                    "blood_bin": resolved_bin,
                    "expected": expected_version,
                    "output": ver_out,
                    "returncode": ver_proc.returncode,
                }
        except OSError as exc:
            checks["blood_version"] = {
                "status": "fail",
                "blood_bin": resolved_bin,
                "expected": expected_version,
                "detail": str(exc),
            }

        temp_ws_dir: Path | None = None
        temp_db_dir: Path | None = None
        try:
            if worker_slot is not None:
                isolated_db = resolve_isolated_db(worker_slot, base_dir=db_dir)
            elif db_dir is not None:
                isolated_db = Path(db_dir).resolve() / "preflight"
            else:
                temp_db_dir = Path(tempfile.mkdtemp(prefix="blood-preflight-db-"))
                isolated_db = temp_db_dir / "preflight"
            isolated_db.parent.mkdir(parents=True, exist_ok=True)

            if workspace is not None:
                check_cwd = workspace.resolve()
            else:
                temp_ws_dir = Path(tempfile.mkdtemp(prefix="blood-preflight-ws-"))
                (temp_ws_dir / "package.blood").write_text(
                    'Package { name: "preflight_probe", version: "0.1.0", caps: [] }\n',
                    encoding="utf-8",
                )
                (temp_ws_dir / "src").mkdir(parents=True, exist_ok=True)
                (temp_ws_dir / "src" / "lib.blood").write_text(
                    "pub fn probe() -> i32 { 0 }\n",
                    encoding="utf-8",
                )
                check_cwd = temp_ws_dir

            lock_cwd: Path | None = None
            if (check_cwd / "package.lock").is_file():
                lock_cwd = check_cwd
            elif (check_cwd.parent / "package.lock").is_file():
                lock_cwd = check_cwd.parent

            fetch_failed = False
            if lock_cwd is not None:
                # Blood v0.0.23 rejects `--db` on `pkg` subcommands.
                fetch_proc = subprocess.run(
                    [resolved_bin, "pkg", "fetch"],
                    cwd=str(lock_cwd),
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                if fetch_proc.returncode != 0:
                    fetch_failed = True
                    checks["blood_check"] = {
                        "status": "fail",
                        "stage": "pkg_fetch",
                        "cwd": str(lock_cwd),
                        "db": str(isolated_db),
                        "returncode": fetch_proc.returncode,
                        "stdout": (fetch_proc.stdout or "").strip(),
                        "stderr": (fetch_proc.stderr or "").strip(),
                    }

            if not fetch_failed:
                chk_proc = subprocess.run(
                    [resolved_bin, "check", "--db", str(isolated_db)],
                    cwd=str(check_cwd),
                    capture_output=True,
                    text=True,
                    timeout=240,
                    check=False,
                )
                checks["blood_check"] = {
                    "status": "ok" if chk_proc.returncode == 0 else "fail",
                    "cwd": str(check_cwd),
                    "db": str(isolated_db),
                    "returncode": chk_proc.returncode,
                    "stdout": (chk_proc.stdout or "").strip(),
                    "stderr": (chk_proc.stderr or "").strip(),
                }
                if lock_cwd is not None:
                    checks["blood_check"]["pkg_fetch_cwd"] = str(lock_cwd)
        except Exception as exc:
            checks["blood_check"] = {"status": "fail", "detail": str(exc)}
        finally:
            if temp_ws_dir is not None and temp_ws_dir.exists():
                shutil.rmtree(temp_ws_dir, ignore_errors=True)
            if temp_db_dir is not None and temp_db_dir.exists():
                shutil.rmtree(temp_db_dir, ignore_errors=True)

    all_ok = all(c.get("status") in ("ok", "not_applicable") for c in checks.values())
    return {
        "command": "preflight",
        "ok": all_ok,
        "checks": checks,
        "message": "Preflight passed" if all_ok else "Preflight failed",
    }


def run_cache_prune(
    blood_bin: str | None = None,
    max_gb: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    resolved_bin = _resolve_blood_bin(blood_bin)
    if not resolved_bin:
        return {
            "command": "cache-prune",
            "ok": False,
            "error": "blood binary not found (pass --blood-bin, set BLOOD_BIN, or add to PATH)",
        }

    cmd = [resolved_bin, "cache", "prune"]
    if max_gb is not None:
        cmd.extend(["--max-gb", str(max_gb)])
    if dry_run:
        cmd.append("--dry-run")

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    except OSError as exc:
        return {"command": "cache-prune", "ok": False, "argv": cmd, "error": str(exc)}

    return {
        "command": "cache-prune",
        "ok": proc.returncode == 0,
        "argv": cmd,
        "returncode": proc.returncode,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "message": "Cache prune succeeded" if proc.returncode == 0 else "Cache prune failed",
    }


def _strip_blood_line_comment(line: str) -> str:
    in_string = False
    escaped = False
    i = 0
    length = len(line)
    while i < length:
        ch = line[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "/" and i + 1 < length and line[i + 1] == "/":
                return line[:i]
        i += 1
    return line


def _scan_python_for_blood_doctor(path: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    source = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return findings

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func_name = ""
        if isinstance(node.func, ast.Attribute):
            func_name = node.func.attr
        elif isinstance(node.func, ast.Name):
            func_name = node.func.id

        if func_name not in ("run", "Popen", "call", "check_call", "check_output", "system"):
            continue
        if not node.args:
            continue

        first_arg = node.args[0]
        flagged = False
        if isinstance(first_arg, (ast.List, ast.Tuple)):
            str_elems = [
                elt.value
                for elt in first_arg.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
            has_doctor = "doctor" in str_elems
            has_blood = any("blood" in s.lower() for s in str_elems) or any(
                isinstance(elt, ast.Name) and "blood" in elt.id.lower() for elt in first_arg.elts
            )
            if has_doctor and has_blood:
                flagged = True
        elif isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
            if BLOOD_DOCTOR_CMD_RE.search(first_arg.value):
                flagged = True

        if flagged:
            findings.append(
                {
                    "rule": "forbidden-blood-doctor",
                    "file": str(path),
                    "line": getattr(node, "lineno", 1),
                    "detail": "Forbidden `blood doctor` invocation in Python script",
                }
            )
    return findings


def _scan_text_script_for_blood_doctor(path: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        stripped = raw.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        code_part = raw.split("#", 1)[0]
        if BLOOD_DOCTOR_CMD_RE.search(code_part):
            findings.append(
                {
                    "rule": "forbidden-blood-doctor",
                    "file": str(path),
                    "line": lineno,
                    "detail": f"Forbidden `blood doctor` invocation: {code_part.strip()}",
                }
            )
    return findings


def run_hazard_scan(
    root: Path,
    workflows: list[Path] | None = None,
    scripts: list[Path] | None = None,
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    root_resolved = root.resolve()

    # 1-3: Scan .blood and package.blood files under root
    if root_resolved.is_dir():
        for file_path in sorted(root_resolved.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(root_resolved)
            rel_parts = set(rel.parts[:-1])

            if file_path.suffix == ".blood":
                lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
                in_non_ffi = bool(rel_parts & NON_FFI_CRATES)
                is_package_manifest = file_path.name == "package.blood"

                if is_package_manifest:
                    full_text = "\n".join(_strip_blood_line_comment(l) for l in lines)
                    for m in UNAUDITED_CRYPTO_DEP_RE.finditer(full_text):
                        findings.append(
                            {
                                "rule": "unaudited-crypto",
                                "file": str(file_path),
                                "line": full_text[: m.start()].count("\n") + 1,
                                "detail": f"Unaudited Blood crypto dependency '{m.group(1)}' in package.blood",
                            }
                        )

                for idx, raw_line in enumerate(lines):
                    lineno = idx + 1
                    code = _strip_blood_line_comment(raw_line)
                    if not code.strip():
                        continue

                    if in_non_ffi and "std.Unsafe" in code:
                        findings.append(
                            {
                                "rule": "unsafe-in-non-ffi",
                                "file": str(file_path),
                                "line": lineno,
                                "detail": "Forbidden `std.Unsafe` usage in non-FFI crate",
                            }
                        )

                    if UNSEEDED_MAP_RE.search(code):
                        allowed = False
                        same_match = ALLOW_UNSEEDED_RE.search(raw_line)
                        if same_match and same_match.group(1).strip():
                            allowed = True
                        elif idx > 0:
                            prev_match = ALLOW_UNSEEDED_RE.search(lines[idx - 1])
                            if prev_match and prev_match.group(1).strip():
                                allowed = True
                        if not allowed:
                            findings.append(
                                {
                                    "rule": "unseeded-map",
                                    "file": str(file_path),
                                    "line": lineno,
                                    "detail": (
                                        "Unseeded std.Map/Set/OrderedMap detected; use std.SecureMap "
                                        "or add `// blood-hazard-allow: unseeded-map: <reason>`"
                                    ),
                                }
                            )

                    if UNAUDITED_CRYPTO_IMPORT_RE.search(code):
                        findings.append(
                            {
                                "rule": "unaudited-crypto",
                                "file": str(file_path),
                                "line": lineno,
                                "detail": f"Unaudited Blood crypto/TLS reference: {code.strip()}",
                            }
                        )

        # 4: kernel/package.blood must declare caps: []
        kernel_dir = root_resolved / "kernel"
        if kernel_dir.is_dir():
            kernel_pkg = kernel_dir / "package.blood"
            if not kernel_pkg.is_file():
                findings.append(
                    {
                        "rule": "kernel-missing-caps",
                        "file": str(kernel_pkg),
                        "line": 1,
                        "detail": "kernel/ exists but kernel/package.blood is missing",
                    }
                )
            else:
                pkg_text = "\n".join(
                    _strip_blood_line_comment(l)
                    for l in kernel_pkg.read_text(encoding="utf-8", errors="replace").splitlines()
                )
                if not CAPS_EMPTY_RE.search(pkg_text):
                    findings.append(
                        {
                            "rule": "kernel-missing-caps",
                            "file": str(kernel_pkg),
                            "line": 1,
                            "detail": "kernel/package.blood must explicitly declare `caps: []`",
                        }
                    )

    # 5: Scan toolchain/CI scripts for forbidden `blood doctor`
    script_targets: list[Path] = []
    if root_resolved.is_dir():
        for p in sorted(root_resolved.rglob("*")):
            if p.is_file() and p.suffix.lower() in (".py", ".sh", ".ps1", ".yml", ".yaml"):
                script_targets.append(p)

    for extra in list(workflows or []) + list(scripts or []):
        extra_p = extra.resolve()
        if extra_p.is_file():
            script_targets.append(extra_p)
        elif extra_p.is_dir():
            for p in sorted(extra_p.rglob("*")):
                if p.is_file() and p.suffix.lower() in (".py", ".sh", ".ps1", ".yml", ".yaml"):
                    script_targets.append(p)

    seen_scripts: set[Path] = set()
    for sp in script_targets:
        if sp in seen_scripts:
            continue
        seen_scripts.add(sp)
        if sp.suffix.lower() == ".py":
            findings.extend(_scan_python_for_blood_doctor(sp))
        else:
            findings.extend(_scan_text_script_for_blood_doctor(sp))

    ok = len(findings) == 0
    return {
        "command": "hazard-scan",
        "ok": ok,
        "root": str(root_resolved),
        "finding_count": len(findings),
        "findings": findings,
        "message": "No hazards detected" if ok else f"Detected {len(findings)} hazard(s)",
    }


def parse_api_diff(diff_text: str) -> dict[str, Any]:
    from_ver = ""
    to_ver = ""
    sections: dict[str, list[dict[str, str]]] = {"removed": [], "changed": [], "added": []}
    current_section: str | None = None

    header_re = re.compile(r"^#\s*api-diff:\s*([^\s]+)\s*->\s*([^\s]+)")
    item_re = re.compile(
        r"^[-*+]\s+(?:pub\s+)?(fn|const|enum|struct|type|trait|mod|static)\s+([A-Za-z_][A-Za-z0-9_]*)"
    )

    for raw in diff_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        hm = header_re.match(line)
        if hm:
            from_ver, to_ver = hm.group(1), hm.group(2)
            continue
        lower = line.lower()
        if lower.startswith("## removed"):
            current_section = "removed"
            continue
        if lower.startswith("## changed"):
            current_section = "changed"
            continue
        if lower.startswith("## added"):
            current_section = "added"
            continue
        if current_section and (line.startswith("- ") or line.startswith("* ") or line.startswith("+ ")):
            im = item_re.match(line)
            if im:
                sections[current_section].append(
                    {"kind": im.group(1), "symbol": im.group(2), "signature": line[2:].strip()}
                )

    return {"from_version": from_ver, "to_version": to_ver, "sections": sections}


def run_upgrade_diff(
    diff_file: Path,
    source_root: Path,
    out_dir: Path,
    from_version: str | None = None,
    to_version: str | None = None,
) -> dict[str, Any]:
    if not diff_file.is_file():
        return {"command": "upgrade-diff", "ok": False, "error": f"Diff file not found: {diff_file}"}

    parsed = parse_api_diff(diff_file.read_text(encoding="utf-8", errors="replace"))
    v_from = from_version or parsed["from_version"] or "unknown"
    v_to = to_version or parsed["to_version"] or "unknown"
    sections = parsed["sections"]

    tracked = [
        {"change": "removed", **item} for item in sections["removed"]
    ] + [
        {"change": "changed", **item} for item in sections["changed"]
    ]

    src_root = source_root.resolve()
    blood_files = sorted(src_root.rglob("*.blood")) if src_root.is_dir() else []

    impacts: list[dict[str, Any]] = []
    for entry in tracked:
        sym = entry["symbol"]
        sym_re = re.compile(rf"\b{re.escape(sym)}\b")
        hits: list[dict[str, Any]] = []
        for bf in blood_files:
            for lineno, raw in enumerate(bf.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
                code = _strip_blood_line_comment(raw)
                if sym_re.search(code):
                    hits.append(
                        {
                            "file": str(bf.relative_to(src_root)).replace("\\", "/"),
                            "line": lineno,
                            "snippet": raw.strip(),
                        }
                    )
        if hits:
            impacts.append({**entry, "hits": hits})

    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = out_dir / "api-diff.txt"
    upgrade_md_path = out_dir / "UPGRADE.md"

    summary_lines = [
        f"# api-diff: {v_from} -> {v_to}",
        f"# removed: {len(sections['removed'])}, changed: {len(sections['changed'])}, added: {len(sections['added'])}",
        f"# impacted_symbols: {len(impacts)}",
        "",
    ]
    for imp in impacts:
        summary_lines.append(
            f"- [{imp['change'].upper()}] {imp['kind']} {imp['symbol']} ({len(imp['hits'])} reference(s))"
        )
    summary_path.write_text("\n".join(summary_lines) + "\n", encoding="utf-8")

    md_lines = [
        f"# Blood Toolchain Upgrade Guide ({v_from} -> {v_to})",
        "",
        "## Summary",
        f"- Removed APIs: {len(sections['removed'])}",
        f"- Changed APIs: {len(sections['changed'])}",
        f"- Added APIs: {len(sections['added'])}",
        f"- Impacted symbols in `{source_root}`: {len(impacts)}",
        "",
        "## Impacted Symbols",
    ]
    if not impacts:
        md_lines.append("No impacted symbols found in source tree.")
    else:
        for imp in impacts:
            md_lines.append(f"### `{imp['symbol']}` ({imp['change']} `{imp['kind']}`)")
            md_lines.append(f"- Upstream signature: `{imp['signature']}`")
            for h in imp["hits"]:
                md_lines.append(f"- `{h['file']}:{h['line']}`: `{h['snippet']}`")
            md_lines.append("")

    md_lines.extend(
        [
            "## Migration Checklist",
            f"- [ ] Run automated syntax/API rewrites: `blood rewrite --pass upgrade-{v_from}-to-{v_to}`",
            "- [ ] Update workspace dependencies: `blood pkg update`",
            "- [ ] Run `blood check --db <isolated_db>`, `blood lint --db <isolated_db>`, and `blood test --db <isolated_db>`",
            "- [ ] Re-run `bootstrap_blood.py hazard-scan` and update `toolchain.lock.json` + `SHA256SUMS.txt`",
            "",
        ]
    )
    upgrade_md_path.write_text("\n".join(md_lines), encoding="utf-8")

    return {
        "command": "upgrade-diff",
        "ok": True,
        "from_version": v_from,
        "to_version": v_to,
        "impacted_count": len(impacts),
        "impacts": impacts,
        "summary_file": str(summary_path),
        "upgrade_guide": str(upgrade_md_path),
        "message": f"Generated upgrade diff and guide in {out_dir}",
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bootstrap_blood.py", description="Blood toolchain CLI")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_verify = sub.add_parser("verify-archive", help="Verify archive SHA-256 against lockfile and SHA256SUMS.txt")
    p_verify.add_argument("--archive", required=True, type=Path)
    p_verify.add_argument("--platform", choices=SUPPORTED_PLATFORMS, default=None)
    p_verify.add_argument("--lockfile", type=Path, default=DEFAULT_LOCKFILE)
    p_verify.add_argument("--checksums", type=Path, default=DEFAULT_CHECKSUMS)
    p_verify.add_argument("--json", action="store_true")

    p_install = sub.add_parser("install", help="Download/verify/extract pinned Blood toolchain atomically")
    p_install.add_argument("--platform", choices=SUPPORTED_PLATFORMS, default=None)
    p_install.add_argument("--dest", required=True, type=Path)
    p_install.add_argument("--archive", type=Path, default=None)
    p_install.add_argument("--lockfile", type=Path, default=DEFAULT_LOCKFILE)
    p_install.add_argument("--checksums", type=Path, default=DEFAULT_CHECKSUMS)
    p_install.add_argument("--json", action="store_true")

    p_pre = sub.add_parser("preflight", help="Run host and Blood toolchain preflight checks")
    p_pre.add_argument("--blood-bin", default=None)
    p_pre.add_argument("--workspace", type=Path, default=None)
    p_pre.add_argument("--db-dir", type=Path, default=None)
    p_pre.add_argument("--worker-slot", default=None)
    p_pre.add_argument("--json", action="store_true")

    p_prune = sub.add_parser("cache-prune", help="Prune Blood compiler cache")
    p_prune.add_argument("--blood-bin", default=None)
    p_prune.add_argument("--max-gb", type=float, default=None)
    p_prune.add_argument("--dry-run", action="store_true")
    p_prune.add_argument("--json", action="store_true")

    p_haz = sub.add_parser("hazard-scan", help="Scan Blood sources and CI scripts for safety hazards")
    p_haz.add_argument("--root", type=Path, default=Path("fractalpus-native"))
    p_haz.add_argument("--workflow", type=Path, action="append", default=[])
    p_haz.add_argument("--scripts", type=Path, action="append", default=[])
    p_haz.add_argument("--json", action="store_true")

    p_upg = sub.add_parser("upgrade-diff", help="Analyze upstream api-diff.txt and generate UPGRADE.md")
    p_upg.add_argument("--diff-file", required=True, type=Path)
    p_upg.add_argument("--source-root", type=Path, default=Path("fractalpus-native"))
    p_upg.add_argument("--out-dir", required=True, type=Path)
    p_upg.add_argument("--from-version", default=None)
    p_upg.add_argument("--to-version", default=None)
    p_upg.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.subcommand == "verify-archive":
        res = verify_archive(
            archive_path=args.archive,
            platform_name=args.platform,
            lockfile_path=args.lockfile,
            checksums_path=args.checksums,
        )
    elif args.subcommand == "install":
        res = install_toolchain(
            dest_dir=args.dest,
            platform_name=args.platform,
            archive_path=args.archive,
            lockfile_path=args.lockfile,
            checksums_path=args.checksums,
        )
    elif args.subcommand == "preflight":
        res = run_preflight(
            blood_bin=args.blood_bin,
            workspace=args.workspace,
            db_dir=args.db_dir,
            worker_slot=args.worker_slot,
        )
    elif args.subcommand == "cache-prune":
        res = run_cache_prune(
            blood_bin=args.blood_bin,
            max_gb=args.max_gb,
            dry_run=args.dry_run,
        )
    elif args.subcommand == "hazard-scan":
        res = run_hazard_scan(
            root=args.root,
            workflows=args.workflow,
            scripts=args.scripts,
        )
    elif args.subcommand == "upgrade-diff":
        res = run_upgrade_diff(
            diff_file=args.diff_file,
            source_root=args.source_root,
            out_dir=args.out_dir,
            from_version=args.from_version,
            to_version=args.to_version,
        )
    else:
        parser.error(f"Unknown subcommand: {args.subcommand}")
        return 2

    _emit(res, as_json=args.json)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
