"""Verified atomic installer for Fractalpus native cutover binaries.

Pure Python 3.10+ stdlib only (+ sibling ``fractalpus.native_cutover.manifest``).
Zero hardcoded usernames or machine-local paths.
"""

from __future__ import annotations

import errno
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.binary_hotswap_guard import atomic_hotswap_binary
from fractalpus.native_cutover.manifest import (
    ALL_NATIVE_TARGETS,
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    MANIFEST_FILENAME,
    NATIVE_TARGETS,
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    UNIFIED_MANIFEST_FILENAME,
    BinaryVerificationResult,
    NativeReleaseManifest,
    asset_name_for,
    atomic_cocommit_slot_manifests,
    build_release_manifest,
    check_host_abi_preflight,
    installed_binary_name,
    parse_sha256sums,
    resolve_host_platform,
    sha256_file,
    verify_binary_sha256,
    verify_manifest_directory,
    write_sha256sums,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_GITHUB_REPO = "josh-p-dev/Fractalpus"
ALLOWED_GITHUB_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)

_REPO_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SEMVER_PATTERN = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?:-(?P<prerelease>[0-9A-Za-z.-]+))?"
    r"(?:\+[0-9A-Za-z.-]+)?$"
)
_SMOKE_TIMEOUT_SECONDS = 5.0
_OLD_NATIVE_BINARY_PREFIXES: tuple[str, ...] = (
    "fractalpus-native.exe",
    "fractalpus-nativew.exe",
    "fractalpus-hooks.exe",
    "fractalpus-native",
    "fractalpus-nativew",
    "fractalpus-hooks",
)
_OLD_NATIVE_ARTIFACT_RE = re.compile(
    r"^(?P<base>[A-Za-z0-9._-]+)\.old\.(?P<pid>\d+)\.(?P<hex>[0-9a-fA-F]{4,})$"
)

_INSTALLER_ORGAN_ID = "fractalpus.native_cutover.installer"
_INSTALLER_CONSUMER_ID = "native_cutover.manager_installer_consumer"
_INSTALLER_ACTIVATION_MECHANISM = (
    "fractalpus/native_cutover/manager.py:NativeCutoverManager.install_and_verify"
)
_INSTALLER_SURFACE = "session_start"
_INSTALLER_EVENT = "native_cutover.installer.verified"


def _emit_installer_telemetry(
    *,
    action: str,
    version: str,
    platform: str,
    effective: bool,
    before: str,
    after: str,
    receipt_id: str,
    ops_dir: Path | str | None = None,
    crashed: bool = False,
    extra_detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit DecisionContractV1/DecisionEffectV1 telemetry (lazy, fail-open)."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        if os.environ.get("FRACTALPUS_OPS_DIR"):
            eff_ops: Path | str | None = None
        elif ops_dir is not None and Path(ops_dir).is_dir():
            eff_ops = ops_dir
        else:
            return None
        detail: dict[str, Any] = {
            "surface": _INSTALLER_SURFACE,
            "event": _INSTALLER_EVENT,
            "action": action,
            "version": version,
            "platform": platform,
        }
        if extra_detail:
            for key, val in extra_detail.items():
                if key == "target":
                    continue
                detail[key] = val
        decision_contract: dict[str, Any] = {
            "schema_version": "DecisionContractV1",
            "producer_id": _INSTALLER_ORGAN_ID,
            "identified_consumer": _INSTALLER_CONSUMER_ID,
            "activation_mechanism": _INSTALLER_ACTIVATION_MECHANISM,
            "default_on": True,
        }
        decision_effect: dict[str, Any] = {
            "schema_version": "DecisionEffectV1",
            "producer_id": _INSTALLER_ORGAN_ID,
            "claimed_state": "EFFECTIVE" if effective else "INVOKED",
            "provenance": "live_execution",
            "crash_count": 1 if crashed else 0,
            "behavioral_delta": {
                "changed": bool(effective),
                "before": str(before),
                "after": str(after),
                "receipt_id": str(receipt_id),
            },
        }
        return record_organ_activation(
            _INSTALLER_ORGAN_ID,
            phase=_INSTALLER_SURFACE,
            invoked=True,
            effective=bool(effective),
            detail=detail,
            ops_dir=eff_ops,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except Exception:
        return None


def validate_github_release_url(url: str) -> str:
    """Validate that ``url`` is a strict HTTPS URL on an allowlisted GitHub host."""
    if not isinstance(url, str) or not url:
        raise ValueError("URL must be a non-empty string.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise ValueError("URL contains control characters.")
    if any(ch.isspace() for ch in url):
        raise ValueError("URL contains whitespace.")
    if "\\" in url:
        raise ValueError("URL contains backslash.")

    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        raise ValueError(f"URL scheme must be 'https', got {parsed.scheme!r}.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("URL must not contain userinfo.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"URL contains invalid port: {exc}") from exc
    if port not in (None, 443):
        raise ValueError(f"URL port must be 443 or omitted, got {port!r}.")

    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ValueError("URL is missing a hostname.")

    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        raise ValueError(f"URL host must not be an IP literal: {hostname!r}.")

    if hostname not in ALLOWED_GITHUB_HOSTS:
        raise ValueError(f"URL host is not in ALLOWED_GITHUB_HOSTS: {hostname!r}.")

    return url


def _validate_version(version: str) -> str:
    if not isinstance(version, str) or not version:
        raise ValueError("Version must be a non-empty string.")
    if version in (".", ".."):
        raise ValueError(f"Invalid version segment: {version!r}.")
    if any(ch in version for ch in ("/", "\\", ":", "\x00")):
        raise ValueError(f"Version contains forbidden path character: {version!r}.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in version):
        raise ValueError(f"Version contains control or whitespace character: {version!r}.")
    return version


def _validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not _REPO_PATTERN.match(repo):
        raise ValueError(f"Invalid GitHub repository slug: {repo!r}.")
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or ".." in owner or ".." in name:
        raise ValueError(f"Invalid GitHub repository slug: {repo!r}.")
    return repo


def _semver_sort_key(version: str) -> tuple[int, tuple[int, int, int], int, tuple[Any, ...], str]:
    match = _SEMVER_PATTERN.match(version)
    if not match:
        return (0, (0, 0, 0), 0, (), version)
    major = int(match.group("major"))
    minor = int(match.group("minor"))
    patch = int(match.group("patch"))
    prerelease = match.group("prerelease")
    if prerelease is None:
        return (1, (major, minor, patch), 1, (), version)
    parts: list[tuple[int, int | str]] = []
    for part in prerelease.split("."):
        if part.isdigit():
            parts.append((0, int(part)))
        else:
            parts.append((1, part))
    return (1, (major, minor, patch), 0, tuple(parts), version)


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce ``validate_github_release_url`` on every HTTP redirect hop."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        validate_github_release_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_url_bytes(url: str, opener: Any, timeout: float) -> bytes:
    validated_url = validate_github_release_url(url)
    if hasattr(opener, "open") and callable(opener.open):
        req = urllib.request.Request(
            validated_url,
            headers={"User-Agent": "Fractalpus-NativeInstaller/1.0"},
        )
        with opener.open(req, timeout=timeout) as resp:
            data = resp.read()
            return bytes(data)
    if callable(opener):
        res = opener(validated_url)
        if isinstance(res, (bytes, bytearray)):
            return bytes(res)
        if hasattr(res, "__enter__") and hasattr(res, "__exit__"):
            with res as resp:
                return bytes(resp.read())
        if hasattr(res, "read") and callable(res.read):
            return bytes(res.read())
        raise TypeError(f"Unsupported opener return type: {type(res).__name__}")
    raise TypeError("opener must be callable or provide an .open() method.")


def _run_smoke_command(cmd: list[str], *, expect_json_ok: bool, timeout: float) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "command": cmd, "returncode": None, "reason": "smoke_timeout"}
    except OSError as exc:
        return {
            "ok": False,
            "command": cmd,
            "returncode": None,
            "reason": f"smoke_exec_error:{exc}",
        }

    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if proc.returncode != 0:
        return {
            "ok": False,
            "command": cmd,
            "returncode": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "reason": f"smoke_nonzero_exit:{proc.returncode}",
        }

    if expect_json_ok:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            return {
                "ok": False,
                "command": cmd,
                "returncode": proc.returncode,
                "stdout": stdout,
                "stderr": stderr,
                "reason": f"smoke_invalid_json:{exc}",
            }
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return {
                "ok": False,
                "command": cmd,
                "returncode": proc.returncode,
                "stdout": stdout,
                "stderr": stderr,
                "reason": "smoke_json_ok_false",
            }
        return {
            "ok": True,
            "command": cmd,
            "returncode": proc.returncode,
            "payload": payload,
        }

    return {
        "ok": True,
        "command": cmd,
        "returncode": proc.returncode,
        "stdout": stdout,
    }


def _run_smoke_test(target: str, binary_path: Path, *, timeout: float = _SMOKE_TIMEOUT_SECONDS) -> dict[str, Any]:
    exe = str(binary_path)
    if target == UNIFIED_BINARY_TARGET:
        checks = [
            _run_smoke_command([exe, "version", "--json"], expect_json_ok=True, timeout=timeout),
            _run_smoke_command([exe, "self-test", "--json"], expect_json_ok=True, timeout=timeout),
        ]
    elif target == "hooks":
        checks = [_run_smoke_command([exe, "--version"], expect_json_ok=False, timeout=timeout)]
    elif target == "bus_comms":
        checks = [
            _run_smoke_command([exe, "--version"], expect_json_ok=False, timeout=timeout),
            _run_smoke_command([exe, "health"], expect_json_ok=True, timeout=timeout),
        ]
    elif target == "autopilot":
        checks = [_run_smoke_command([exe, "version"], expect_json_ok=True, timeout=timeout)]
    else:
        return {"ok": False, "reason": f"unknown_target:{target}", "checks": []}

    all_ok = all(item.get("ok") is True for item in checks)
    return {
        "ok": all_ok,
        "reason": "ok" if all_ok else str(next(item["reason"] for item in checks if not item.get("ok"))),
        "checks": checks,
    }


def _is_locked_file_error(exc: BaseException) -> bool:
    """Return True if ``exc`` indicates a locked/in-use file on Windows or POSIX."""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        winerror = getattr(exc, "winerror", None)
        if winerror in (5, 32):
            return True
        if exc.errno in (errno.EACCES, errno.EBUSY):
            return True
    return False


def purge_stale_old_native_files(
    directory: Path | str,
    *,
    binary_prefixes: Sequence[str] | None = None,
    max_age_s: float = 0.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Purge stale ``*.old.<pid>.<hex>`` native binary artifacts from ``directory``."""
    t0 = time.perf_counter()
    target_dir = Path(directory)
    allowed_prefixes = {
        prefix.lower()
        for prefix in (
            binary_prefixes if binary_prefixes is not None else _OLD_NATIVE_BINARY_PREFIXES
        )
    }
    candidates: list[str] = []
    removed: list[str] = []
    bytes_reclaimed = 0
    skipped_locked: list[str] = []
    failed: list[dict[str, str]] = []

    if target_dir.is_dir():
        now = time.time()
        try:
            entries = sorted(target_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            failed.append({"path": str(target_dir), "error": f"{type(exc).__name__}: {exc}"})
            entries = []

        for entry in entries:
            match = _OLD_NATIVE_ARTIFACT_RE.match(entry.name)
            if not match:
                continue
            if match.group("base").lower() not in allowed_prefixes:
                continue
            try:
                if not entry.is_file():
                    continue
                stat_result = entry.stat()
            except OSError as exc:
                failed.append({"path": str(entry), "error": f"{type(exc).__name__}: {exc}"})
                continue

            if max_age_s > 0.0 and (now - stat_result.st_mtime) < max_age_s:
                continue

            entry_str = str(entry)
            candidates.append(entry_str)
            if dry_run:
                bytes_reclaimed += stat_result.st_size
                continue

            try:
                entry.unlink()
            except OSError as exc:
                if isinstance(exc, PermissionError) or _is_locked_file_error(exc):
                    skipped_locked.append(entry_str)
                else:
                    failed.append({"path": entry_str, "error": f"{type(exc).__name__}: {exc}"})
            else:
                removed.append(entry_str)
                bytes_reclaimed += stat_result.st_size

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "ok": not failed,
        "directory": str(target_dir),
        "dry_run": bool(dry_run),
        "candidates": candidates,
        "removed": removed,
        "removed_count": len(removed),
        "bytes_reclaimed": bytes_reclaimed,
        "skipped_locked": skipped_locked,
        "failed": failed,
        "elapsed_ms": elapsed_ms,
    }


def replace_file_rename_aside(
    src: Path | str,
    dest: Path | str,
    *,
    make_executable: bool = True,
    expected_sha384: str | None = None,
    canary_fn: Callable[[Path], bool | None] | None = None,
) -> dict[str, Any]:
    """Atomically replace ``dest`` with ``src``, using Windows-safe rename-aside if locked."""
    src_path = Path(src)
    dest_path = Path(dest)
    tmp_path: Path | None = None
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.parent / f".tmp.{dest_path.name}.{os.getpid()}.{secrets.token_hex(4)}"
        shutil.copy2(src_path, tmp_path)
        if make_executable and os.name != "nt":
            os.chmod(tmp_path, 0o755)
        if expected_sha384 is not None:
            res = atomic_hotswap_binary(
                dest_path,
                tmp_path,
                expected_sha384,
                canary_fn=canary_fn,
            )
            if res.ok:
                tmp_path = None
            elif tmp_path.exists():
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                tmp_path = None
            return {
                "ok": res.ok,
                "path": str(dest_path),
                "method": "sha384_hotswap",
                "aside_path": res.backup_path,
                "error_code": res.error_code,
                "rolled_back": res.rolled_back,
                "sha384": res.sha384,
                "detail": res.detail,
            }
        try:
            os.replace(tmp_path, dest_path)
            tmp_path = None
            return {
                "ok": True,
                "path": str(dest_path),
                "method": "atomic_replace",
                "aside_path": None,
            }
        except OSError as exc:
            if not _is_locked_file_error(exc) or not dest_path.exists():
                raise
            aside_path = (
                dest_path.parent / f"{dest_path.name}.old.{os.getpid()}.{secrets.token_hex(4)}"
            )
            os.replace(dest_path, aside_path)
            try:
                os.replace(tmp_path, dest_path)
                tmp_path = None
            except Exception:
                # Best-effort restore of the previous file if final replace fails.
                if aside_path.exists() and not dest_path.exists():
                    try:
                        os.replace(aside_path, dest_path)
                    except OSError:
                        pass
                raise
            try:
                aside_path.unlink(missing_ok=True)
            except OSError:
                pass
            old_purge = purge_stale_old_native_files(
                dest_path.parent,
                binary_prefixes=(dest_path.name,),
            )
            return {
                "ok": True,
                "path": str(dest_path),
                "method": "rename_aside",
                "aside_path": str(aside_path),
                "old_purge": old_purge,
            }
    except Exception as exc:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {
            "ok": False,
            "path": str(dest_path),
            "method": "failed",
            "error": f"{type(exc).__name__}: {exc}",
        }


def _slot_dedupe_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _windowless_companion_names(target: str, platform_name: str) -> tuple[str, str] | None:
    """Return ``(asset_name, installed_name)`` for the Windows GUI companion binary, or None."""
    if target == UNIFIED_BINARY_TARGET and platform_name.startswith("windows-"):
        return (f"fractalpus-nativew-{platform_name}.exe", "fractalpus-nativew.exe")
    return None


def _append_dual_sha256sums_entries(
    sums_path: Path,
    *,
    installed_name: str,
    asset_name: str,
    sha256: str,
) -> None:
    """Idempotently upsert both installed and asset SHA256SUMS entries, preserving existing lines."""
    entries: dict[str, str] = {}
    if sums_path.is_file():
        entries.update(parse_sha256sums(sums_path))
    digest = sha256.lower()
    entries[installed_name] = digest
    entries[asset_name] = digest
    lines = [f"{entries[name]}  {name}" for name in sorted(entries)]
    sums_path.parent.mkdir(parents=True, exist_ok=True)
    sums_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def discover_native_binary_slots(
    *,
    primary_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    home_dir: Path | str | None = None,
    python_executable: Path | str | None = None,
    binary_name: str | None = None,
    extra_slots: Sequence[Path | str] | None = None,
    include_ambient: bool = True,
) -> list[Path]:
    """Discover deduplicated native binary slot directories."""
    slots: list[Path] = []
    seen: set[str] = set()

    def _add(candidate: Path | str | None, *, require_exists: bool) -> None:
        if candidate is None:
            return
        raw = str(candidate).strip()
        if not raw:
            return
        p = Path(raw)
        if require_exists and not p.is_dir():
            return
        key = _slot_dedupe_key(p)
        if key in seen:
            return
        seen.add(key)
        slots.append(p)

    _add(primary_dir, require_exists=False)
    if extra_slots is not None:
        for extra in extra_slots:
            _add(extra, require_exists=False)

    if repo_root is not None:
        _add(Path(repo_root) / ".ops" / "native", require_exists=True)

    if include_ambient:
        py_exe = Path(python_executable or sys.executable)
        py_dir = py_exe.parent
        _add(py_dir / ("Scripts" if os.name == "nt" else "bin"), require_exists=True)
        _add(py_dir, require_exists=True)

        home = Path(home_dir) if home_dir is not None else Path.home()
        _add(home / ".local" / "bin", require_exists=True)
        _add(home / ".config" / "fractalpus" / "bin", require_exists=True)

        env_bin_dir = os.environ.get("FRACTALPUS_NATIVE_BIN_DIR", "").strip()
        if env_bin_dir:
            _add(env_bin_dir, require_exists=True)

        if os.name == "nt":
            local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
            if local_app_data:
                _add(Path(local_app_data) / "Programs" / "Fractalpus" / "bin", require_exists=True)
                _add(Path(local_app_data) / "fractalpus" / "bin", require_exists=True)

        if binary_name:
            found = shutil.which(binary_name)
            if found:
                _add(Path(found).parent, require_exists=True)

    return slots


def mirror_installed_native_binary(
    source_binary: Path | str,
    *,
    target: str,
    platform_name: str,
    sha256: str | None = None,
    slots: Sequence[Path | str] | None = None,
    primary_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    home_dir: Path | str | None = None,
    python_executable: Path | str | None = None,
    extra_slots: Sequence[Path | str] | None = None,
    include_ambient: bool = True,
    ops_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Mirror an installed native binary across discovered slots with dual SHA256SUMS parity."""
    src_path = Path(source_binary)
    actual_sha = sha256 or sha256_file(src_path)
    asset_name = asset_name_for(target, platform_name)
    installed_name = installed_binary_name(target, platform_name)
    companion_names = _windowless_companion_names(target, platform_name)
    companion_src: Path | None = None
    companion_sha: str | None = None
    if companion_names is not None:
        _, companion_installed_name = companion_names
        candidate_companion = src_path.parent / companion_installed_name
        if candidate_companion.is_file():
            try:
                is_same_as_src = candidate_companion.resolve() == src_path.resolve()
            except OSError:
                is_same_as_src = False
            if not is_same_as_src:
                companion_src = candidate_companion
                companion_sha = sha256_file(companion_src)

    if slots is not None:
        resolved_slots: list[Path] = []
        seen: set[str] = set()
        for slot in slots:
            p = Path(slot)
            key = _slot_dedupe_key(p)
            if key not in seen:
                seen.add(key)
                resolved_slots.append(p)
    else:
        resolved_slots = discover_native_binary_slots(
            primary_dir=primary_dir,
            repo_root=repo_root,
            home_dir=home_dir,
            python_executable=python_executable,
            binary_name=installed_name,
            extra_slots=extra_slots,
            include_ambient=include_ambient,
        )

    slot_results: list[dict[str, Any]] = []
    mirrored_slots: list[str] = []
    unwritable_slots: list[str] = []
    primary_ok = True
    primary_key = _slot_dedupe_key(Path(primary_dir)) if primary_dir is not None else None

    for slot in resolved_slots:
        slot_key = _slot_dedupe_key(slot)
        dest_path = slot / installed_name
        try:
            try:
                is_self = src_path.resolve() == dest_path.resolve()
            except OSError:
                is_self = False

            if is_self:
                copy_res: dict[str, Any] = {
                    "ok": True,
                    "path": str(dest_path),
                    "method": "self_skip",
                    "aside_path": None,
                }
            else:
                copy_res = replace_file_rename_aside(src_path, dest_path, make_executable=True)

            if not copy_res.get("ok"):
                err = str(copy_res.get("error") or "replace_failed")
                entry: dict[str, Any] = {
                    "slot": str(slot),
                    "ok": False,
                    "reason": "unwritable_slot",
                    "error": err,
                    "copy": copy_res,
                }
                slot_results.append(entry)
                unwritable_slots.append(str(slot))
                if primary_key is not None and slot_key == primary_key:
                    primary_ok = False
                continue

            companion_mirrored = False
            extra_sums_entries: dict[str, str] = {}
            if companion_src is not None and companion_names is not None and companion_sha is not None:
                companion_asset_name, companion_installed_name = companion_names
                companion_dest = slot / companion_installed_name
                try:
                    companion_is_self = companion_src.resolve() == companion_dest.resolve()
                except OSError:
                    companion_is_self = False
                if companion_is_self:
                    companion_copy_ok = True
                else:
                    companion_copy_res = replace_file_rename_aside(
                        companion_src, companion_dest, make_executable=True
                    )
                    companion_copy_ok = bool(companion_copy_res.get("ok"))
                if companion_copy_ok:
                    extra_sums_entries[companion_installed_name] = companion_sha
                    extra_sums_entries[companion_asset_name] = companion_sha
                    companion_mirrored = True
            sums_receipt = atomic_cocommit_slot_manifests(
                slot,
                target=target,
                platform_name=platform_name,
                sha256=actual_sha,
                include_prefixed_sums=True,
                include_main_sums=True,
                extra_entries=extra_sums_entries or None,
                binary_path=dest_path,
            )
            old_purge = purge_stale_old_native_files(slot)
            slot_results.append(
                {
                    "slot": str(slot),
                    "ok": True,
                    "method": copy_res.get("method"),
                    "path": str(dest_path),
                    "sha256sums": sums_receipt,
                    "generation_id": sums_receipt.get("generation_id", ""),
                    "manifest_path": sums_receipt.get("manifest_path", ""),
                    "companion_mirrored": companion_mirrored,
                    "old_purge": old_purge,
                }
            )
            mirrored_slots.append(str(slot))
        except (PermissionError, OSError) as exc:
            slot_results.append(
                {
                    "slot": str(slot),
                    "ok": False,
                    "reason": "unwritable_slot",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            unwritable_slots.append(str(slot))
            if primary_key is not None and slot_key == primary_key:
                primary_ok = False

    any_ok_or_empty = bool(mirrored_slots) or not resolved_slots
    _emit_installer_telemetry(
        action="mirror_native_slots",
        version=target,
        platform=platform_name,
        effective=any_ok_or_empty,
        before=f"source:{src_path.name}",
        after=f"mirrored:{len(mirrored_slots)}:unwritable:{len(unwritable_slots)}",
        receipt_id=f"mirror:{target}:{platform_name}:{actual_sha[:12]}",
        ops_dir=ops_dir,
        extra_detail={
            "mirrored_count": len(mirrored_slots),
            "unwritable_count": len(unwritable_slots),
            "asset_name": asset_name,
            "installed_name": installed_name,
        },
    )
    old_purge_summary = {
        "removed_count": sum(
            int((item.get("old_purge") or {}).get("removed_count", 0)) for item in slot_results
        ),
        "bytes_reclaimed": sum(
            int((item.get("old_purge") or {}).get("bytes_reclaimed", 0)) for item in slot_results
        ),
        "skipped_locked_count": sum(
            len((item.get("old_purge") or {}).get("skipped_locked", ())) for item in slot_results
        ),
        "elapsed_ms": sum(
            float((item.get("old_purge") or {}).get("elapsed_ms", 0.0)) for item in slot_results
        ),
    }
    return {
        "ok": any_ok_or_empty,
        "primary_ok": primary_ok,
        "mirrored_slots": mirrored_slots,
        "unwritable_slots": unwritable_slots,
        "slot_results": slot_results,
        "sha256": actual_sha,
        "asset_name": asset_name,
        "installed_name": installed_name,
        "old_purge_summary": old_purge_summary,
    }


@dataclass(frozen=True)
class InstallResult:
    """Result record returned by ``NativeBinaryInstaller`` install operations."""

    ok: bool
    version: str
    platform: str
    install_dir: str
    installed_binaries: dict[str, str]
    verified_hashes: dict[str, str]
    sha256sums_path: str | None
    manifest_path: str | None
    smoke_results: dict[str, dict[str, Any]]
    abi_preflight: dict[str, Any] | None
    reason: str
    rolled_back: bool = False
    binary_mode: str = "none"
    verified: bool = False
    mirror_receipt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "version": self.version,
            "platform": self.platform,
            "install_dir": self.install_dir,
            "installed_binaries": dict(self.installed_binaries),
            "verified_hashes": dict(self.verified_hashes),
            "sha256sums_path": self.sha256sums_path,
            "manifest_path": self.manifest_path,
            "smoke_results": dict(self.smoke_results),
            "abi_preflight": dict(self.abi_preflight) if self.abi_preflight is not None else None,
            "reason": self.reason,
            "rolled_back": self.rolled_back,
            "binary_mode": self.binary_mode,
            "verified": self.verified,
            "mirror_receipt": dict(self.mirror_receipt) if self.mirror_receipt is not None else None,
        }


class NativeBinaryInstaller:
    """Install, verify, and resolve Fractalpus native binaries atomically."""

    def __init__(
        self,
        install_root: Path | str | None = None,
        ops_dir: Path | str | None = None,
    ) -> None:
        self.install_root = self.default_bin_root(install_root)
        self.ops_dir: Path | str | None = ops_dir

    @classmethod
    def default_bin_root(cls, install_root: Path | str | None = None) -> Path:
        if install_root is not None:
            return Path(install_root)
        env_root = os.environ.get("FRACTALPUS_NATIVE_BIN_DIR", "").strip()
        if env_root:
            return Path(env_root)
        return Path.home() / ".config" / "fractalpus" / "bin"

    def version_dir(self, version: str) -> Path:
        clean_version = _validate_version(version)
        return self.install_root / clean_version

    def install_from_dist(
        self,
        dist_dir: Path | str,
        version: str,
        *,
        platform_name: str | None = None,
        targets: Sequence[str] | None = None,
        smoke_test: bool = True,
        check_abi: bool = True,
        mirror_slots: bool = False,
        extra_mirror_slots: Sequence[Path | str] | None = None,
        repo_root: Path | str | None = None,
        home_dir: Path | str | None = None,
        python_executable: Path | str | None = None,
    ) -> InstallResult:
        clean_version = _validate_version(version)
        resolved_platform = platform_name if platform_name is not None else resolve_host_platform()
        selected_targets = tuple(targets) if targets is not None else tuple(NATIVE_TARGETS)
        target_dir = self.version_dir(clean_version)
        dist_path = Path(dist_dir)

        installed_binaries: dict[str, str] = {}
        verified_hashes: dict[str, str] = {}
        smoke_results: dict[str, dict[str, Any]] = {}
        abi_preflight: dict[str, Any] | None = None

        def _fail(reason: str, *, rolled_back: bool = True) -> InstallResult:
            _emit_installer_telemetry(
                action="install_from_dist",
                version=clean_version,
                platform=resolved_platform,
                effective=False,
                before=f"dist:{clean_version}",
                after=f"failed:{reason}",
                receipt_id=f"install_fail:{clean_version}:{reason}",
                ops_dir=self.ops_dir,
                extra_detail={
                    "reason": reason,
                    "rolled_back": rolled_back,
                },
            )
            return InstallResult(
                ok=False,
                version=clean_version,
                platform=resolved_platform,
                install_dir=str(target_dir),
                installed_binaries=installed_binaries,
                verified_hashes=verified_hashes,
                sha256sums_path=None,
                manifest_path=None,
                smoke_results=smoke_results,
                abi_preflight=abi_preflight,
                reason=reason,
                rolled_back=rolled_back,
            )

        if targets is not None and not selected_targets:
            return _fail("no_targets_requested")
        for target in selected_targets:
            if target not in ALL_NATIVE_TARGETS:
                return _fail(f"unsupported_target:{target}")

        if not dist_path.is_dir():
            return _fail(f"dist_dir_not_found:{dist_path}")

        primary_sums_path = dist_path / SHA256SUMS_FILENAME
        main_sums_path = dist_path / MAIN_RELEASE_SHA256SUMS_FILENAME
        unified_asset_name = asset_name_for(UNIFIED_BINARY_TARGET, resolved_platform)
        unified_installed_name = installed_binary_name(UNIFIED_BINARY_TARGET, resolved_platform)
        unified_asset_present = (dist_path / unified_asset_name).is_file()

        has_primary = primary_sums_path.is_file()
        has_main = main_sums_path.is_file()
        if not has_primary and not has_main:
            return _fail(f"missing_sha256sums:{primary_sums_path}")

        sums_path = primary_sums_path if has_primary else main_sums_path
        fallback_sums_path: Path | None = main_sums_path if (has_primary and has_main) else None

        combined_sum_keys: set[str] = set()
        for candidate_sums in (sums_path, fallback_sums_path):
            if candidate_sums is None:
                continue
            try:
                combined_sum_keys.update(parse_sha256sums(candidate_sums).keys())
            except Exception as exc:
                return _fail(f"invalid_sha256sums:{exc}")

        if targets is None and unified_asset_present:
            legacy_present = any(
                (dist_path / asset_name_for(t, resolved_platform)).is_file()
                for t in NATIVE_TARGETS
            )
            unified_listed = (
                unified_asset_name in combined_sum_keys
                or unified_installed_name in combined_sum_keys
            )
            if unified_listed or not legacy_present:
                selected_targets = (UNIFIED_BINARY_TARGET,)

        is_unified_only = selected_targets == (UNIFIED_BINARY_TARGET,)
        binary_mode = "unified" if UNIFIED_BINARY_TARGET in selected_targets else "legacy"
        manifest_filename = UNIFIED_MANIFEST_FILENAME if is_unified_only else MANIFEST_FILENAME

        manifest_path = dist_path / manifest_filename
        active_manifest_path: Path | None = manifest_path if manifest_path.is_file() else None
        if active_manifest_path is not None:
            try:
                NativeReleaseManifest.load_json(active_manifest_path)
            except Exception as exc:
                return _fail(f"invalid_manifest:{exc}")

        source_assets: dict[str, tuple[Path, str]] = {}
        for target in selected_targets:
            asset_name = asset_name_for(target, resolved_platform)
            src_path = dist_path / asset_name
            vr = verify_binary_sha256(
                src_path,
                sha256sums_path=sums_path,
                fallback_sha256sums_path=fallback_sums_path,
                manifest_path=active_manifest_path,
                asset_name=asset_name,
                target=target,
                platform_name=resolved_platform,
            )
            if not vr.verified or vr.expected_sha256 is None:
                return _fail(f"source_verification_failed:{target}:{vr.reason}")
            source_assets[target] = (src_path, vr.expected_sha256)

        companion_names = (
            _windowless_companion_names(UNIFIED_BINARY_TARGET, resolved_platform)
            if UNIFIED_BINARY_TARGET in selected_targets
            else None
        )
        companion_source: tuple[Path, str, str, str] | None = None
        if companion_names is not None:
            companion_asset_name, companion_installed_name = companion_names
            companion_src_path: Path | None = None
            if (dist_path / companion_asset_name).is_file():
                companion_src_path = dist_path / companion_asset_name
            elif (dist_path / companion_installed_name).is_file():
                companion_src_path = dist_path / companion_installed_name
            if companion_src_path is not None:
                actual_companion_sha = sha256_file(companion_src_path)
                expected_companion_sha: str | None = None
                if (
                    companion_asset_name in combined_sum_keys
                    or companion_installed_name in combined_sum_keys
                ):
                    for candidate_sums in (sums_path, fallback_sums_path):
                        if candidate_sums is None:
                            continue
                        parsed_sums = parse_sha256sums(candidate_sums)
                        for key in (companion_asset_name, companion_installed_name):
                            if key in parsed_sums:
                                expected_companion_sha = parsed_sums[key]
                                break
                        if expected_companion_sha is not None:
                            break
                    if expected_companion_sha is None or not hmac.compare_digest(
                        actual_companion_sha.lower(), expected_companion_sha.lower()
                    ):
                        return _fail("source_verification_failed:nativew:sha256_mismatch")
                else:
                    expected_companion_sha = actual_companion_sha
                companion_source = (
                    companion_src_path,
                    expected_companion_sha,
                    companion_asset_name,
                    companion_installed_name,
                )

        token = secrets.token_hex(8)
        staging_dir = self.install_root / f".staging-{clean_version}-{token}"
        backup_dir: Path | None = None

        try:
            self.install_root.mkdir(parents=True, exist_ok=True)
            staging_dir.mkdir(parents=True, exist_ok=False)

            staged_paths: dict[str, Path] = {}
            for target in selected_targets:
                src_path, expected_sha = source_assets[target]
                dest_name = installed_binary_name(target, resolved_platform)
                staged_path = staging_dir / dest_name
                shutil.copy2(src_path, staged_path)
                if os.name != "nt":
                    os.chmod(staged_path, 0o755)
                actual_sha = sha256_file(staged_path)
                if not hmac.compare_digest(actual_sha.lower(), expected_sha.lower()):
                    return _fail(f"staged_hash_mismatch:{target}")
                staged_paths[target] = staged_path
                verified_hashes[target] = actual_sha
                installed_binaries[target] = str(target_dir / dest_name)

            staged_companion_path: Path | None = None
            if companion_source is not None:
                (
                    companion_src_path,
                    expected_companion_sha,
                    companion_asset_name,
                    companion_installed_name,
                ) = companion_source
                staged_companion_path = staging_dir / companion_installed_name
                shutil.copy2(companion_src_path, staged_companion_path)
                if os.name != "nt":
                    os.chmod(staged_companion_path, 0o755)
                actual_companion_sha = sha256_file(staged_companion_path)
                if not hmac.compare_digest(
                    actual_companion_sha.lower(), expected_companion_sha.lower()
                ):
                    return _fail("staged_hash_mismatch:nativew")
                verified_hashes["nativew"] = actual_companion_sha
                installed_binaries["nativew"] = str(target_dir / companion_installed_name)

            if check_abi:
                abi_targets: dict[str, dict[str, Any]] = {}
                abi_ok = True
                first_failure_reason = ""
                for target in selected_targets:
                    abi_res = check_host_abi_preflight(
                        staged_paths[target],
                        platform_name=resolved_platform,
                    )
                    abi_targets[target] = abi_res.to_dict()
                    if not abi_res.ok and abi_ok:
                        abi_ok = False
                        first_failure_reason = f"abi_preflight_failed:{target}:{abi_res.reason}"
                abi_preflight = {
                    "ok": abi_ok,
                    "platform": resolved_platform,
                    "targets": abi_targets,
                }
                if not abi_ok:
                    return _fail(first_failure_reason)

            if smoke_test:
                for target in selected_targets:
                    smoke_res = _run_smoke_test(target, staged_paths[target])
                    smoke_results[target] = smoke_res
                    if not smoke_res.get("ok"):
                        return _fail(f"smoke_test_failed:{target}:{smoke_res.get('reason')}")

            staged_manifest = build_release_manifest(
                staging_dir,
                clean_version,
                platforms=(resolved_platform,),
                targets=selected_targets,
                require_all=True,
                use_installed_names=True,
            )
            staged_sums_path = staging_dir / SHA256SUMS_FILENAME
            staged_main_sums_path = staging_dir / MAIN_RELEASE_SHA256SUMS_FILENAME
            staged_manifest_path = staging_dir / manifest_filename
            write_sha256sums(
                staged_manifest.entries,
                staged_sums_path,
                use_installed_names=True,
                include_dual_entries=True,
            )
            write_sha256sums(
                staged_manifest.entries,
                staged_main_sums_path,
                use_installed_names=True,
                include_dual_entries=True,
            )
            staged_manifest.write_json(staged_manifest_path)

            verify_results = verify_manifest_directory(
                staging_dir,
                manifest_filename=manifest_filename,
            )
            for name, vr in verify_results.items():
                if not vr.verified:
                    return _fail(f"staging_manifest_verification_failed:{name}:{vr.reason}")

            if companion_source is not None and "nativew" in verified_hashes:
                _, _, companion_asset_name, companion_installed_name = companion_source
                _append_dual_sha256sums_entries(
                    staged_sums_path,
                    installed_name=companion_installed_name,
                    asset_name=companion_asset_name,
                    sha256=verified_hashes["nativew"],
                )
                _append_dual_sha256sums_entries(
                    staged_main_sums_path,
                    installed_name=companion_installed_name,
                    asset_name=companion_asset_name,
                    sha256=verified_hashes["nativew"],
                )

            promoted_in_place = False
            if target_dir.exists():
                backup_dir = self.install_root / f".backup-{clean_version}-{token}"
                try:
                    os.replace(target_dir, backup_dir)
                except OSError as exc:
                    if not _is_locked_file_error(exc):
                        raise
                    promoted_in_place = True
                    backup_dir = None
                    for target in selected_targets:
                        dest_name = installed_binary_name(target, resolved_platform)
                        res = replace_file_rename_aside(
                            staged_paths[target],
                            target_dir / dest_name,
                            make_executable=True,
                        )
                        if not res.get("ok"):
                            return _fail(f"in_place_promote_failed:{target}:{res.get('error')}")
                    if staged_companion_path is not None and companion_source is not None:
                        _, _, _, companion_installed_name = companion_source
                        comp_res = replace_file_rename_aside(
                            staged_companion_path,
                            target_dir / companion_installed_name,
                            make_executable=True,
                        )
                        if not comp_res.get("ok"):
                            return _fail(
                                f"in_place_promote_failed:nativew:{comp_res.get('error')}"
                            )
                    for meta_path in (staged_sums_path, staged_main_sums_path, staged_manifest_path):
                        meta_res = replace_file_rename_aside(
                            meta_path,
                            target_dir / meta_path.name,
                            make_executable=False,
                        )
                        if not meta_res.get("ok"):
                            return _fail(
                                f"in_place_promote_failed:{meta_path.name}:{meta_res.get('error')}"
                            )

            if not promoted_in_place:
                try:
                    os.replace(staging_dir, target_dir)
                except Exception as exc:
                    if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
                        try:
                            os.replace(backup_dir, target_dir)
                        except OSError:
                            pass
                    return _fail(f"atomic_promote_failed:{exc}")

            if backup_dir is not None and backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)

            mirror_receipt: dict[str, Any] | None = None
            if mirror_slots:
                include_ambient = not (
                    bool(os.environ.get("PYTEST_CURRENT_TEST"))
                    and home_dir is None
                    and extra_mirror_slots is None
                )
                per_target_receipts: dict[str, dict[str, Any]] = {}
                for target in selected_targets:
                    dest_name = installed_binary_name(target, resolved_platform)
                    per_target_receipts[target] = mirror_installed_native_binary(
                        target_dir / dest_name,
                        target=target,
                        platform_name=resolved_platform,
                        sha256=verified_hashes.get(target),
                        primary_dir=target_dir,
                        repo_root=repo_root,
                        home_dir=home_dir,
                        python_executable=python_executable,
                        extra_slots=extra_mirror_slots,
                        include_ambient=include_ambient,
                        ops_dir=self.ops_dir,
                    )
                mirror_receipt = {
                    "ok": all(r.get("ok") for r in per_target_receipts.values()),
                    "targets": per_target_receipts,
                }

            _emit_installer_telemetry(
                action="install_from_dist",
                version=clean_version,
                platform=resolved_platform,
                effective=True,
                before=f"dist:{clean_version}",
                after=f"installed:{clean_version}:{binary_mode}",
                receipt_id=f"install:{clean_version}:{resolved_platform}",
                ops_dir=self.ops_dir,
                extra_detail={
                    "binary_mode": binary_mode,
                    "subjects": sorted(installed_binaries.keys()),
                },
            )

            return InstallResult(
                ok=True,
                version=clean_version,
                platform=resolved_platform,
                install_dir=str(target_dir),
                installed_binaries=installed_binaries,
                verified_hashes=verified_hashes,
                sha256sums_path=str(target_dir / SHA256SUMS_FILENAME),
                manifest_path=str(target_dir / manifest_filename),
                smoke_results=smoke_results,
                abi_preflight=abi_preflight,
                reason="installed_and_verified",
                rolled_back=False,
                binary_mode=binary_mode,
                verified=True,
                mirror_receipt=mirror_receipt,
            )
        except Exception as exc:
            return _fail(f"install_error:{exc}")
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

    def install_from_github_release(
        self,
        version: str,
        *,
        repo: str = DEFAULT_GITHUB_REPO,
        platform_name: str | None = None,
        targets: Sequence[str] | None = None,
        opener: Callable[..., Any] | None = None,
        smoke_test: bool = True,
        check_abi: bool = True,
        timeout: float = 60.0,
        mirror_slots: bool = True,
        extra_mirror_slots: Sequence[Path | str] | None = None,
        repo_root: Path | str | None = None,
        home_dir: Path | str | None = None,
        python_executable: Path | str | None = None,
    ) -> InstallResult:
        clean_version = _validate_version(version)
        clean_repo = _validate_repo(repo)
        resolved_platform = platform_name if platform_name is not None else resolve_host_platform()
        selected_targets = tuple(targets) if targets is not None else tuple(NATIVE_TARGETS)
        target_dir = self.version_dir(clean_version)
        tag = clean_version if clean_version.startswith("v") else f"v{clean_version}"

        def _fail(reason: str) -> InstallResult:
            return InstallResult(
                ok=False,
                version=clean_version,
                platform=resolved_platform,
                install_dir=str(target_dir),
                installed_binaries={},
                verified_hashes={},
                sha256sums_path=None,
                manifest_path=None,
                smoke_results={},
                abi_preflight=None,
                reason=reason,
                rolled_back=True,
            )

        if not selected_targets:
            return _fail("no_targets_requested")
        for target in selected_targets:
            if target not in ALL_NATIVE_TARGETS:
                return _fail(f"unsupported_target:{target}")

        base_url = f"https://github.com/{clean_repo}/releases/download/{tag}"
        sums_url = validate_github_release_url(f"{base_url}/{SHA256SUMS_FILENAME}")
        manifest_url = validate_github_release_url(f"{base_url}/{MANIFEST_FILENAME}")
        asset_urls: dict[str, tuple[str, str]] = {}
        for target in selected_targets:
            asset_name = asset_name_for(target, resolved_platform)
            asset_urls[target] = (
                asset_name,
                validate_github_release_url(f"{base_url}/{asset_name}"),
            )

        active_opener: Any = (
            opener
            if opener is not None
            else urllib.request.build_opener(_AllowlistedRedirectHandler())
        )

        with tempfile.TemporaryDirectory(prefix="fractalpus-release-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            try:
                sums_bytes = _fetch_url_bytes(sums_url, active_opener, timeout)
            except Exception as exc:
                return _fail(f"download_sha256sums_failed:{exc}")
            (tmp_path / SHA256SUMS_FILENAME).write_bytes(sums_bytes)

            try:
                manifest_bytes = _fetch_url_bytes(manifest_url, active_opener, timeout)
            except (urllib.error.HTTPError, FileNotFoundError):
                manifest_bytes = None
            except Exception as exc:
                # Manifest is optional on GitHub releases; ignore 404/absent errors only.
                if "404" in str(exc):
                    manifest_bytes = None
                else:
                    return _fail(f"download_manifest_failed:{exc}")
            if manifest_bytes is not None:
                (tmp_path / MANIFEST_FILENAME).write_bytes(manifest_bytes)

            for target, (asset_name, url) in asset_urls.items():
                try:
                    data = _fetch_url_bytes(url, active_opener, timeout)
                except Exception as exc:
                    return _fail(f"download_asset_failed:{target}:{exc}")
                (tmp_path / asset_name).write_bytes(data)

            return self.install_from_dist(
                tmp_path,
                clean_version,
                platform_name=resolved_platform,
                targets=selected_targets,
                smoke_test=smoke_test,
                check_abi=check_abi,
                mirror_slots=mirror_slots,
                extra_mirror_slots=extra_mirror_slots,
                repo_root=repo_root,
                home_dir=home_dir,
                python_executable=python_executable,
            )

    def install_unified_from_github_release(
        self,
        version: str,
        *,
        repo: str = DEFAULT_GITHUB_REPO,
        platform_name: str | None = None,
        opener: Callable[..., Any] | None = None,
        smoke_test: bool = True,
        check_abi: bool = True,
        timeout: float = 60.0,
        mirror_slots: bool = True,
        extra_mirror_slots: Sequence[Path | str] | None = None,
        repo_root: Path | str | None = None,
        home_dir: Path | str | None = None,
        python_executable: Path | str | None = None,
    ) -> InstallResult:
        clean_version = _validate_version(version)
        clean_repo = _validate_repo(repo)
        resolved_platform = platform_name if platform_name is not None else resolve_host_platform()
        target_dir = self.version_dir(clean_version)
        tag = clean_version if clean_version.startswith("v") else f"v{clean_version}"

        def _fail(reason: str) -> InstallResult:
            return InstallResult(
                ok=False,
                version=clean_version,
                platform=resolved_platform,
                install_dir=str(target_dir),
                installed_binaries={},
                verified_hashes={},
                sha256sums_path=None,
                manifest_path=None,
                smoke_results={},
                abi_preflight=None,
                reason=reason,
                rolled_back=True,
            )

        def _is_not_found(exc: Exception) -> bool:
            if isinstance(exc, FileNotFoundError):
                return True
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                return True
            return "404" in str(exc)

        asset_name = asset_name_for(UNIFIED_BINARY_TARGET, resolved_platform)
        base_url = f"https://github.com/{clean_repo}/releases/download/{tag}"
        main_sums_url = validate_github_release_url(f"{base_url}/{MAIN_RELEASE_SHA256SUMS_FILENAME}")
        fallback_sums_url = validate_github_release_url(f"{base_url}/{SHA256SUMS_FILENAME}")
        manifest_url = validate_github_release_url(f"{base_url}/{UNIFIED_MANIFEST_FILENAME}")
        asset_url = validate_github_release_url(f"{base_url}/{asset_name}")

        active_opener: Any = (
            opener
            if opener is not None
            else urllib.request.build_opener(_AllowlistedRedirectHandler())
        )

        with tempfile.TemporaryDirectory(prefix="fractalpus-unified-release-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            selected_sums_bytes: bytes | None = None

            try:
                main_sums_bytes = _fetch_url_bytes(main_sums_url, active_opener, timeout)
            except Exception as exc:
                if not _is_not_found(exc):
                    return _fail(f"download_sha256sums_failed:{exc}")
                main_sums_bytes = None

            if main_sums_bytes is not None:
                try:
                    main_parsed = parse_sha256sums(main_sums_bytes.decode("utf-8"))
                except Exception as exc:
                    return _fail(f"invalid_sha256sums:{exc}")
                if asset_name in main_parsed:
                    selected_sums_bytes = main_sums_bytes

            if selected_sums_bytes is None:
                try:
                    fallback_bytes = _fetch_url_bytes(fallback_sums_url, active_opener, timeout)
                except Exception as exc:
                    return _fail(f"download_sha256sums_failed:{exc}")
                try:
                    parse_sha256sums(fallback_bytes.decode("utf-8"))
                except Exception as exc:
                    return _fail(f"invalid_sha256sums:{exc}")
                selected_sums_bytes = fallback_bytes

            (tmp_path / SHA256SUMS_FILENAME).write_bytes(selected_sums_bytes)

            try:
                manifest_bytes = _fetch_url_bytes(manifest_url, active_opener, timeout)
            except Exception as exc:
                if _is_not_found(exc):
                    manifest_bytes = None
                else:
                    return _fail(f"download_manifest_failed:{exc}")
            if manifest_bytes is not None:
                (tmp_path / UNIFIED_MANIFEST_FILENAME).write_bytes(manifest_bytes)

            try:
                asset_data = _fetch_url_bytes(asset_url, active_opener, timeout)
            except Exception as exc:
                return _fail(f"download_asset_failed:{UNIFIED_BINARY_TARGET}:{exc}")
            (tmp_path / asset_name).write_bytes(asset_data)

            companion_names = _windowless_companion_names(UNIFIED_BINARY_TARGET, resolved_platform)
            if companion_names is not None:
                companion_asset_name, _ = companion_names
                companion_url = validate_github_release_url(f"{base_url}/{companion_asset_name}")
                try:
                    companion_data: bytes | None = _fetch_url_bytes(
                        companion_url, active_opener, timeout
                    )
                except Exception as exc:  # noqa: BLE001
                    if _is_not_found(exc):
                        companion_data = None
                    else:
                        companion_data = None
                if companion_data is not None:
                    (tmp_path / companion_asset_name).write_bytes(companion_data)

            return self.install_from_dist(
                tmp_path,
                clean_version,
                platform_name=resolved_platform,
                targets=(UNIFIED_BINARY_TARGET,),
                smoke_test=smoke_test,
                check_abi=check_abi,
                mirror_slots=mirror_slots,
                extra_mirror_slots=extra_mirror_slots,
                repo_root=repo_root,
                home_dir=home_dir,
                python_executable=python_executable,
            )

    def verify_installed(
        self,
        version: str,
        *,
        platform_name: str | None = None,
        targets: Sequence[str] | None = None,
    ) -> dict[str, BinaryVerificationResult]:
        clean_version = _validate_version(version)
        resolved_platform = platform_name if platform_name is not None else resolve_host_platform()
        selected_targets = tuple(targets) if targets is not None else tuple(NATIVE_TARGETS)
        vdir = self.version_dir(clean_version)
        sums_path = vdir / SHA256SUMS_FILENAME
        fallback_sums_path = vdir / MAIN_RELEASE_SHA256SUMS_FILENAME

        results: dict[str, BinaryVerificationResult] = {}
        for target in selected_targets:
            manifest_filename = (
                UNIFIED_MANIFEST_FILENAME
                if target == UNIFIED_BINARY_TARGET
                else MANIFEST_FILENAME
            )
            manifest_path = vdir / manifest_filename
            active_manifest_path: Path | None = (
                manifest_path if manifest_path.is_file() else None
            )
            binary_name = installed_binary_name(target, resolved_platform)
            binary_path = vdir / binary_name
            results[target] = verify_binary_sha256(
                binary_path,
                sha256sums_path=sums_path,
                fallback_sha256sums_path=fallback_sums_path,
                manifest_path=active_manifest_path,
                asset_name=binary_name,
                target=target,
                platform_name=resolved_platform,
            )
        all_verified = bool(results) and all(vr.verified for vr in results.values())
        _emit_installer_telemetry(
            action="verify_installed",
            version=clean_version,
            platform=resolved_platform,
            effective=all_verified,
            before=f"installed:{clean_version}",
            after=f"verified:{all_verified}:count={len(results)}",
            receipt_id=f"verify:{clean_version}:{resolved_platform}",
            ops_dir=self.ops_dir,
            extra_detail={
                "subjects": sorted(results.keys()),
            },
        )
        return results

    def _discover_latest_version(self) -> str | None:
        if not self.install_root.is_dir():
            return None
        candidates: list[str] = []
        for entry in self.install_root.iterdir():
            if not entry.is_dir():
                continue
            if entry.name.startswith("."):
                continue
            try:
                candidates.append(_validate_version(entry.name))
            except ValueError:
                continue
        if not candidates:
            return None
        candidates.sort(key=_semver_sort_key)
        return candidates[-1]

    def resolve_verified_binary(
        self,
        target: str,
        version: str | None = None,
        *,
        platform_name: str | None = None,
    ) -> tuple[Path | None, BinaryVerificationResult]:
        if target not in ALL_NATIVE_TARGETS:
            raise ValueError(f"Unsupported native target: {target!r}.")
        resolved_platform = platform_name if platform_name is not None else resolve_host_platform()
        binary_name = installed_binary_name(target, resolved_platform)

        if version is None:
            selected_version = self._discover_latest_version()
            if selected_version is None:
                return (
                    None,
                    BinaryVerificationResult(
                        verified=False,
                        tampered=False,
                        target=target,
                        platform=resolved_platform,
                        asset_name=binary_name,
                        binary_path=None,
                        expected_sha256=None,
                        actual_sha256=None,
                        reason="no_installed_version",
                    ),
                )
        else:
            selected_version = _validate_version(version)

        vdir = self.version_dir(selected_version)
        binary_path = vdir / binary_name
        sums_path = vdir / SHA256SUMS_FILENAME
        fallback_sums_path = vdir / MAIN_RELEASE_SHA256SUMS_FILENAME
        manifest_filename = (
            UNIFIED_MANIFEST_FILENAME
            if target == UNIFIED_BINARY_TARGET
            else MANIFEST_FILENAME
        )
        manifest_path = vdir / manifest_filename
        active_manifest_path: Path | None = manifest_path if manifest_path.is_file() else None

        result = verify_binary_sha256(
            binary_path,
            sha256sums_path=sums_path,
            fallback_sha256sums_path=fallback_sums_path,
            manifest_path=active_manifest_path,
            asset_name=binary_name,
            target=target,
            platform_name=resolved_platform,
        )
        if result.verified is True:
            _emit_installer_telemetry(
                action="resolve_verified_binary",
                version=selected_version,
                platform=resolved_platform,
                effective=True,
                before=f"installed:{selected_version}:{target}",
                after=f"resolved_verified:{selected_version}:{target}",
                receipt_id=f"resolve:{selected_version}:{target}:verified",
                ops_dir=self.ops_dir,
                extra_detail={
                    "subject": target,
                    "verified": True,
                    "reason": result.reason,
                },
            )
            return (binary_path, result)
        if result.tampered is True:
            _emit_installer_telemetry(
                action="resolve_verified_binary",
                version=selected_version,
                platform=resolved_platform,
                effective=False,
                before=f"installed:{selected_version}:{target}",
                after=f"tampered:{selected_version}:{target}:{result.reason}",
                receipt_id=f"resolve:{selected_version}:{target}:tampered",
                ops_dir=self.ops_dir,
                extra_detail={
                    "subject": target,
                    "verified": False,
                    "tampered": True,
                    "reason": result.reason,
                },
            )
        return (None, result)


# ---------------------------------------------------------------------------
# SING-7A: Single content-addressed native binary store, pointer swap & GC
# ---------------------------------------------------------------------------

_CONTENT_ADDRESSED_SHA_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CONTENT_ADDRESSED_FILE_RE = re.compile(
    r"^fractalpus-native\.(?P<sha>[A-Za-z0-9][A-Za-z0-9._-]*?)(?P<ext>\.exe)?$"
)
_POINTER_FILENAME = "fractalpus-native.current"


def _is_windows_platform(platform_name: str | None) -> bool:
    if platform_name is not None:
        return platform_name.strip().lower().startswith("win")
    return os.name == "nt"


def _resolve_store_home(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: Path | str | None = None,
    is_win: bool = False,
) -> Path:
    if home_dir is not None:
        return Path(home_dir)
    effective_env: Mapping[str, str] = os.environ if env is None else env
    raw = (
        (effective_env.get("USERPROFILE") or effective_env.get("HOME"))
        if is_win
        else (effective_env.get("HOME") or effective_env.get("USERPROFILE"))
    )
    if raw and raw.strip():
        return Path(raw.strip())
    return Path.home()


def resolve_content_addressed_store_dir(
    store_dir: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home_dir: Path | str | None = None,
    platform_name: str | None = None,
) -> Path:
    """Resolve the single content-addressed binary store directory.

    Windows default: ``%LOCALAPPDATA%/fractalpus/bin``.
    POSIX default: ``$XDG_DATA_HOME/fractalpus/bin`` or ``~/.local/share/fractalpus/bin``.
    """
    if store_dir is not None:
        return Path(store_dir)
    effective_env: Mapping[str, str] = os.environ if env is None else env
    is_win = _is_windows_platform(platform_name)
    if is_win:
        local_appdata = effective_env.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            return Path(local_appdata) / "fractalpus" / "bin"
        home = _resolve_store_home(env=effective_env, home_dir=home_dir, is_win=True)
        return home / "AppData" / "Local" / "fractalpus" / "bin"
    xdg_data = effective_env.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        return Path(xdg_data) / "fractalpus" / "bin"
    home = _resolve_store_home(env=effective_env, home_dir=home_dir, is_win=False)
    return home / ".local" / "share" / "fractalpus" / "bin"


def resolve_pointer_file_path(
    pointer_path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home_dir: Path | str | None = None,
    platform_name: str | None = None,
) -> Path:
    """Resolve the atomic pointer file path (``~/.local/bin/fractalpus-native.current``)."""
    if pointer_path is not None:
        return Path(pointer_path)
    is_win = _is_windows_platform(platform_name)
    home = _resolve_store_home(env=env, home_dir=home_dir, is_win=is_win)
    return home / ".local" / "bin" / _POINTER_FILENAME


def content_addressed_binary_name(
    sha: str,
    *,
    platform_name: str | None = None,
) -> str:
    """Return the versioned immutable filename ``fractalpus-native.<sha>[.exe]``."""
    clean_sha = str(sha).strip()
    if (
        not clean_sha
        or ".." in clean_sha
        or not _CONTENT_ADDRESSED_SHA_RE.match(clean_sha)
    ):
        raise ValueError(f"Invalid content-addressed sha: {sha!r}.")
    ext = ".exe" if _is_windows_platform(platform_name) else ""
    return f"fractalpus-native.{clean_sha}{ext}"


def _atomic_write_pointer(pointer: Path, target: Path) -> None:
    """Atomically write ``target`` path into ``pointer`` via temp file + ``os.replace``."""
    pointer.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = pointer.parent / f".tmp.{pointer.name}.{os.getpid()}.{secrets.token_hex(4)}"
    try:
        tmp_path.write_text(f"{target}\n", encoding="utf-8", newline="\n")
        os.replace(tmp_path, pointer)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_active_pointer_path(pointer: Path) -> Path | None:
    try:
        raw = pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    target = Path(raw)
    if not target.is_absolute():
        target = pointer.parent / target
    return target


def gc_content_addressed_binaries(
    *,
    store_dir: Path | str | None = None,
    keep_releases: int = 2,
    pointer_path: Path | str | None = None,
    active_path: Path | str | None = None,
    dry_run: bool = False,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Prune old unreferenced content-addressed binaries while keeping recent/active ones.

    ``keep_releases`` is caller-configurable (default ``2``). Locked files
    (``PermissionError``, ``WinError 32``, ``EACCES``, ``EBUSY``) are skipped
    gracefully without failing GC or install.
    """
    if keep_releases < 0:
        raise ValueError(f"keep_releases must be >= 0, got {keep_releases}.")

    resolved_store = resolve_content_addressed_store_dir(
        store_dir,
        env=env,
        home_dir=home_dir,
        platform_name=platform_name,
    )
    resolved_pointer = resolve_pointer_file_path(
        pointer_path,
        env=env,
        home_dir=home_dir,
        platform_name=platform_name,
    )

    pinned_keys: set[str] = set()
    if active_path is not None:
        pinned_keys.add(_slot_dedupe_key(Path(active_path)))
    pointer_target = _read_active_pointer_path(resolved_pointer)
    if pointer_target is not None:
        pinned_keys.add(_slot_dedupe_key(pointer_target))

    kept: list[str] = []
    removed: list[str] = []
    skipped_locked: list[str] = []
    failed: list[dict[str, str]] = []
    bytes_reclaimed = 0

    candidates: list[tuple[int, str, Path, int]] = []
    if resolved_store.is_dir():
        try:
            entries = list(resolved_store.iterdir())
        except OSError as exc:
            failed.append({"path": str(resolved_store), "error": f"{type(exc).__name__}: {exc}"})
            entries = []
        for entry in entries:
            if not _CONTENT_ADDRESSED_FILE_RE.match(entry.name):
                continue
            try:
                if not entry.is_file():
                    continue
                st = entry.stat()
            except OSError as exc:
                failed.append({"path": str(entry), "error": f"{type(exc).__name__}: {exc}"})
                continue
            candidates.append((st.st_mtime_ns, entry.name.lower(), entry, st.st_size))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    for idx, (_mtime_ns, _name_key, entry, size) in enumerate(candidates):
        entry_str = str(entry)
        entry_key = _slot_dedupe_key(entry)
        if idx < keep_releases or entry_key in pinned_keys:
            kept.append(entry_str)
            continue
        if dry_run:
            removed.append(entry_str)
            bytes_reclaimed += size
            continue
        try:
            entry.unlink()
        except OSError as exc:
            if _is_locked_file_error(exc):
                skipped_locked.append(entry_str)
            else:
                failed.append({"path": entry_str, "error": f"{type(exc).__name__}: {exc}"})
        else:
            removed.append(entry_str)
            bytes_reclaimed += size

    return {
        "ok": not failed,
        "store_dir": str(resolved_store),
        "keep_releases": keep_releases,
        "dry_run": bool(dry_run),
        "kept": kept,
        "removed": removed,
        "skipped_locked": skipped_locked,
        "failed": failed,
        "bytes_reclaimed": bytes_reclaimed,
    }


def install_content_addressed_binary(
    source_binary: Path | str,
    sha: str,
    *,
    store_dir: Path | str | None = None,
    pointer_path: Path | str | None = None,
    shim_path: Path | str | None = None,
    keep_releases: int = 2,
    run_gc: bool = False,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    home_dir: Path | str | None = None,
    make_executable: bool = True,
) -> dict[str, Any]:
    """Install ``source_binary`` into the content-addressed store and atomically swap pointer.

    Never overwrites an existing/in-use older ``<old_sha>`` binary, eliminating
    Windows ``WinError 32`` lock storms during upgrades.
    """
    src_path = Path(source_binary)
    if not src_path.is_file():
        return {
            "ok": False,
            "sha": str(sha).strip(),
            "reason": "source_binary_missing",
            "binary_path": None,
        }

    resolved_store = resolve_content_addressed_store_dir(
        store_dir,
        env=env,
        home_dir=home_dir,
        platform_name=platform_name,
    )
    resolved_pointer = resolve_pointer_file_path(
        pointer_path,
        env=env,
        home_dir=home_dir,
        platform_name=platform_name,
    )
    dest_name = content_addressed_binary_name(sha, platform_name=platform_name)
    dest_path = resolved_store / dest_name
    resolved_store.mkdir(parents=True, exist_ok=True)

    reused_existing = False
    tmp_path: Path | None = None
    try:
        if dest_path.is_file():
            reused_existing = True
        else:
            tmp_path = (
                resolved_store / f".tmp.{dest_name}.{os.getpid()}.{secrets.token_hex(4)}"
            )
            shutil.copy2(src_path, tmp_path)
            if make_executable and not _is_windows_platform(platform_name):
                os.chmod(tmp_path, 0o755)
            os.replace(tmp_path, dest_path)
            tmp_path = None
        _atomic_write_pointer(resolved_pointer, dest_path)
    except (OSError, ValueError) as exc:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {
            "ok": False,
            "sha": str(sha).strip(),
            "reason": f"install_failed:{type(exc).__name__}",
            "error": str(exc),
            "store_dir": str(resolved_store),
            "binary_path": str(dest_path),
            "pointer_path": str(resolved_pointer),
        }

    shim_result: dict[str, Any] | None = None
    if shim_path is not None:
        shim_result = replace_file_rename_aside(
            dest_path,
            shim_path,
            make_executable=make_executable,
        )

    gc_result: dict[str, Any] | None = None
    if run_gc:
        gc_result = gc_content_addressed_binaries(
            store_dir=resolved_store,
            keep_releases=keep_releases,
            pointer_path=resolved_pointer,
            active_path=dest_path,
            platform_name=platform_name,
            env=env,
            home_dir=home_dir,
        )

    return {
        "ok": True,
        "sha": str(sha).strip(),
        "store_dir": str(resolved_store),
        "binary_path": str(dest_path),
        "pointer_path": str(resolved_pointer),
        "reused_existing": reused_existing,
        "sha256": sha256_file(dest_path),
        "shim": shim_result,
        "gc": gc_result,
    }
