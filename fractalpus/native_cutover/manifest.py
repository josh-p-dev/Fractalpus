"""Release matrix manifest, SHA-256 verification, and ABI preflight for native binaries.

Pure Python 3.10+ stdlib module. Designed for PEP 420 implicit namespace package
``fractalpus.native_cutover`` (no ``__init__.py``).
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as _dt
import hashlib
import hmac
import json
import os
import platform as _platform
import re
import secrets
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from fractalpus.fs_atomic import atomic_replace_with_retry
from fractalpus.fs_atomic import atomic_write_text as _fs_atomic_write_text
from fractalpus.native_cutover.cutover_resolver_cell import (
    _ALLOWED_NESTED as _ALLOWED_NESTED,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _AUTO_REPAIRABLE_EXACT_REASONS as _AUTO_REPAIRABLE_EXACT_REASONS,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _AUTO_REPAIRABLE_PREFIX_REASONS as _AUTO_REPAIRABLE_PREFIX_REASONS,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _HEX_COMMIT_RE as _HEX_COMMIT_RE,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _MANIFEST_ACTIVATION_MECHANISM as _MANIFEST_ACTIVATION_MECHANISM,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _MANIFEST_CONSUMER_ID as _MANIFEST_CONSUMER_ID,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _MANIFEST_EVENT as _MANIFEST_EVENT,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _MANIFEST_ORGAN_ID as _MANIFEST_ORGAN_ID,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _MANIFEST_SURFACE as _MANIFEST_SURFACE,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _NON_BINARY_SUFFIXES as _NON_BINARY_SUFFIXES,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _SHA256_LINE_RE as _SHA256_LINE_RE,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _TRUSTED_RECEIPT_TIMESTAMP_KEYS as _TRUSTED_RECEIPT_TIMESTAMP_KEYS,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    ALLOWED_TRUSTED_RECEIPT_KINDS as ALLOWED_TRUSTED_RECEIPT_KINDS,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    ALLOWED_TRUSTED_RECEIPT_SOURCES as ALLOWED_TRUSTED_RECEIPT_SOURCES,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    DEFAULT_MIN_EXPECTED_VECTORS as DEFAULT_MIN_EXPECTED_VECTORS,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    DOMAIN_SUBCOMMAND_MAP as DOMAIN_SUBCOMMAND_MAP,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    MIN_EXPECTED_VECTORS as MIN_EXPECTED_VECTORS,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    THIN_GUI_TRAMPOLINE_MAX_BYTES as THIN_GUI_TRAMPOLINE_MAX_BYTES,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _canonical_target_identity as _canonical_target_identity,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _emit_manifest_decision_effect as _emit_manifest_decision_effect,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _is_auto_repairable_reason as _is_auto_repairable_reason,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _parse_sha256sums_text as _parse_sha256sums_text,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    _resolve_manifest_entry as _resolve_manifest_entry,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    auto_repair_stale_sha256sums as auto_repair_stale_sha256sums,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    build_domain_argv as build_domain_argv,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    canonical_domain_subcommand as canonical_domain_subcommand,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    check_gui_trampoline_size as check_gui_trampoline_size,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    check_host_abi_preflight as check_host_abi_preflight,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    clear_resolver_caches as clear_resolver_caches,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    get_resolver_cache_stats as get_resolver_cache_stats,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    is_unified_native_binary as is_unified_native_binary,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    parse_sha256sums as parse_sha256sums,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    validate_oracle_target_report as validate_oracle_target_report,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    validate_trusted_local_receipt as validate_trusted_local_receipt,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    verify_binary_sha256 as verify_binary_sha256,
)
from fractalpus.native_cutover.cutover_resolver_cell import (
    verify_manifest_directory as verify_manifest_directory,
)

SCHEMA_VERSION: str = "1.0"
BLOOD_TOOLCHAIN_VERSION: str = "0.0.23"
BLOOD_TOOLCHAIN_TAG: str = "v0.0.23"
NATIVE_TARGETS: tuple[str, ...] = ("hooks", "bus_comms", "autopilot")
UNIFIED_BINARY_TARGET: str = "native"
ALL_NATIVE_TARGETS: tuple[str, ...] = (
    "native",
    "hooks",
    "bus_comms",
    "autopilot",
    "nativew",
    "hooksw",
    "bus_commsw",
    "autopilotw",
)
UNIFIED_CRATE_DOMAINS: tuple[str, ...] = (
    "hooks",
    "status",
    "bus-comms",
    "autopilot",
    "smartscripts",
    "architect",
    "memory",
    "mcp",
    "oracle",
    "board",
    "octopus-brain",
    "quality-gates",
    "wire-mesh",
    "kernel",
)
SUPPORTED_PLATFORMS: tuple[str, ...] = ("windows-x86_64", "macos-arm64", "linux-x86_64")
SHA256SUMS_FILENAME: str = "fractalpus-native-SHA256SUMS.txt"
MAIN_RELEASE_SHA256SUMS_FILENAME: str = "SHA256SUMS.txt"
MANIFEST_FILENAME: str = "fractalpus-native-manifest.json"
UNIFIED_MANIFEST_FILENAME: str = "fractalpus-native-unified-manifest.json"
TRUSTED_RECEIPT_FILENAMES: tuple[str, ...] = (
    "native_build_receipt.json",
    "upgrade_receipt.json",
    "native_upgrade_receipt.json",
    "install_receipt.json",
)
PINNED_BLOOD_TOOLCHAIN_SHA256: dict[str, dict[str, str]] = {
    "windows-x86_64": {
        "archive": "blood-0.0.23-windows-x86_64.zip",
        "sha256": "5db3eb5c56217271f373b0000e5e6f8943a2eb22bf043af9d9da8aa95a2869dc",
        "url": (
            "https://github.com/anomalyco/blood/releases/download/"
            "v0.0.23/blood-0.0.23-windows-x86_64.zip"
        ),
        "binary_relpath": "bin/blood.exe",
    },
    "macos-arm64": {
        "archive": "blood-0.0.23-macos-arm64.tar.gz",
        "sha256": "f211878a859e2c230a952092a10b07979783afc18d68ab321f4ea927c3e34355",
        "url": (
            "https://github.com/anomalyco/blood/releases/download/"
            "v0.0.23/blood-0.0.23-macos-arm64.tar.gz"
        ),
        "binary_relpath": "blood",
    },
    "linux-x86_64": {
        "archive": "blood-0.0.23-linux-x86_64.tar.gz",
        "sha256": "22bc7b4896607dfc0d69dab91db54416b94367b81646e77d12054f682866ec9a",
        "url": (
            "https://github.com/anomalyco/blood/releases/download/"
            "v0.0.23/blood-0.0.23-linux-x86_64.tar.gz"
        ),
        "binary_relpath": "blood",
    },
}

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_MACHO_MAGICS: tuple[bytes, ...] = (
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xce",
)
_CHUNK_SIZE = 65536


def _validate_target(target: str) -> str:
    if not isinstance(target, str) or target not in ALL_NATIVE_TARGETS:
        raise ValueError(
            f"Unsupported native target {target!r}; expected one of {ALL_NATIVE_TARGETS}"
        )
    return target


def _validate_platform(platform_name: str) -> str:
    if not isinstance(platform_name, str) or platform_name not in SUPPORTED_PLATFORMS:
        raise ValueError(
            f"Unsupported platform {platform_name!r}; expected one of {SUPPORTED_PLATFORMS}"
        )
    return platform_name


def _validate_sha256_hex(digest: str, *, context: str = "sha256") -> str:
    if not isinstance(digest, str):
        raise ValueError(f"Invalid {context}: expected string")
    normalized = digest.strip().lower()
    if not _SHA256_HEX_RE.match(normalized):
        raise ValueError(
            f"Invalid {context} digest {digest!r}: expected 64 lowercase hex characters"
        )
    return normalized


def _validate_safe_filename(filename: str) -> str:
    if not isinstance(filename, str) or not filename:
        raise ValueError(f"Unsafe filename: empty or non-string ({filename!r})")
    if "\x00" in filename:
        raise ValueError(f"Unsafe filename contains NUL byte: {filename!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in filename):
        raise ValueError(f"Unsafe filename contains control characters: {filename!r}")
    if filename in (".", "..") or ".." in filename.split("/"):
        raise ValueError(f"Unsafe filename traversal: {filename!r}")
    if ".." in filename.split("\\"):
        raise ValueError(f"Unsafe filename traversal: {filename!r}")
    if "/" in filename or "\\" in filename or ":" in filename:
        raise ValueError(f"Unsafe filename contains path separator or drive: {filename!r}")
    if (
        filename.startswith("/")
        or filename.startswith("\\")
        or PurePosixPath(filename).is_absolute()
        or PureWindowsPath(filename).is_absolute()
    ):
        raise ValueError(f"Unsafe absolute filename: {filename!r}")
    if filename != filename.strip():
        raise ValueError(f"Unsafe filename has leading or trailing whitespace: {filename!r}")
    return filename


def _atomic_write_text(path: Path | str, content: str) -> Path:
    dest = Path(path)
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    _fs_atomic_write_text(dest, normalized, encoding="utf-8")
    return dest


def _detect_abi_format(binary_path: Path) -> str:
    try:
        with binary_path.open("rb") as fh:
            head = fh.read(4)
    except OSError:
        return "unknown"
    if len(head) >= 2 and head[:2] == b"MZ":
        return "PE"
    if len(head) >= 4 and head[:4] == b"\x7fELF":
        return "ELF"
    if len(head) >= 4 and head[:4] in _MACHO_MAGICS:
        return "Mach-O"
    return "unknown"


def _utc_now_iso() -> str:
    return (
        _dt.datetime.now(tz=_dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


@dataclasses.dataclass(frozen=True)
class PlatformBinaryEntry:
    target: str
    platform: str
    asset_name: str
    installed_name: str
    sha256: str
    size_bytes: int
    blood_version: str = BLOOD_TOOLCHAIN_VERSION
    abi_format: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "platform": self.platform,
            "asset_name": self.asset_name,
            "installed_name": self.installed_name,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "blood_version": self.blood_version,
            "abi_format": self.abi_format,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PlatformBinaryEntry:
        if not isinstance(data, Mapping):
            raise ValueError("PlatformBinaryEntry data must be a mapping")
        target = _validate_target(str(data["target"]))
        plat = _validate_platform(str(data["platform"]))
        asset_name = _validate_safe_filename(str(data["asset_name"]))
        installed_name = _validate_safe_filename(str(data["installed_name"]))
        sha256 = _validate_sha256_hex(str(data["sha256"]), context=f"entry {asset_name}")
        size_bytes = int(data["size_bytes"])
        if size_bytes < 0:
            raise ValueError(f"size_bytes must be non-negative for {asset_name}")
        blood_version = str(data.get("blood_version", BLOOD_TOOLCHAIN_VERSION))
        abi_format = str(data.get("abi_format", ""))
        return cls(
            target=target,
            platform=plat,
            asset_name=asset_name,
            installed_name=installed_name,
            sha256=sha256,
            size_bytes=size_bytes,
            blood_version=blood_version,
            abi_format=abi_format,
        )


@dataclasses.dataclass(frozen=True)
class NativeReleaseManifest:
    schema_version: str
    version: str
    blood_toolchain_version: str
    generated_utc: str
    commit_sha: str
    entries: tuple[PlatformBinaryEntry, ...]
    generation_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "version": self.version,
            "blood_toolchain_version": self.blood_toolchain_version,
            "generated_utc": self.generated_utc,
            "commit_sha": self.commit_sha,
            "entries": [entry.to_dict() for entry in self.entries],
        }
        if self.generation_id:
            payload["generation_id"] = self.generation_id
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NativeReleaseManifest:
        if not isinstance(data, Mapping):
            raise ValueError("NativeReleaseManifest data must be a mapping")
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, list):
            raise ValueError("NativeReleaseManifest 'entries' must be a list")
        entries = tuple(PlatformBinaryEntry.from_dict(item) for item in raw_entries)
        return cls(
            schema_version=str(data["schema_version"]),
            version=str(data["version"]),
            blood_toolchain_version=str(data["blood_toolchain_version"]),
            generated_utc=str(data["generated_utc"]),
            commit_sha=str(data.get("commit_sha", "")),
            entries=entries,
            generation_id=str(data.get("generation_id", "")),
        )

    def entry_for(self, target: str, platform: str) -> PlatformBinaryEntry | None:
        for entry in self.entries:
            if entry.target == target and entry.platform == platform:
                return entry
        return None

    def write_json(self, path: Path | str) -> Path:
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=False) + "\n"
        return _atomic_write_text(path, payload)

    @classmethod
    def load_json(cls, path: Path | str) -> NativeReleaseManifest:
        raw = Path(path).read_text(encoding="utf-8")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError(f"Manifest JSON in {path} must be an object")
        return cls.from_dict(parsed)


@dataclasses.dataclass(frozen=True)
class BinaryVerificationResult:
    verified: bool
    tampered: bool
    target: str | None
    platform: str | None
    asset_name: str | None
    binary_path: str | None
    expected_sha256: str | None
    actual_sha256: str | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "tampered": self.tampered,
            "target": self.target,
            "platform": self.platform,
            "asset_name": self.asset_name,
            "binary_path": self.binary_path,
            "expected_sha256": self.expected_sha256,
            "actual_sha256": self.actual_sha256,
            "reason": self.reason,
        }


@dataclasses.dataclass(frozen=True)
class AbiPreflightResult:
    ok: bool
    platform: str
    vcruntime_present: bool | None
    executable_bit_ok: bool | None
    binary_format: str | None
    binary_magic_ok: bool | None
    reason: str
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "platform": self.platform,
            "vcruntime_present": self.vcruntime_present,
            "executable_bit_ok": self.executable_bit_ok,
            "binary_format": self.binary_format,
            "binary_magic_ok": self.binary_magic_ok,
            "reason": self.reason,
            "details": dict(self.details),
        }


def resolve_host_platform(
    system: str | None = None, machine: str | None = None
) -> str:
    sys_name = (_platform.system() if system is None else system).strip().lower()
    mach_name = (_platform.machine() if machine is None else machine).strip().lower()

    if sys_name == "windows" and mach_name in ("amd64", "x86_64"):
        return "windows-x86_64"
    if sys_name == "darwin" and mach_name in ("arm64", "aarch64"):
        return "macos-arm64"
    if sys_name == "linux" and mach_name in ("x86_64", "amd64"):
        return "linux-x86_64"

    raise ValueError(
        f"Unsupported host platform: system={sys_name!r}, machine={mach_name!r}"
    )


def _target_slug(target: str) -> str:
    _validate_target(target)
    return target.replace("_", "-")


def asset_name_for(target: str, platform_name: str) -> str:
    slug = _target_slug(target)
    plat = _validate_platform(platform_name)
    ext = ".exe" if plat.startswith("windows-") else ""
    return f"fractalpus-{slug}-{plat}{ext}"


def installed_binary_name(target: str, platform_name: str | None = None) -> str:
    slug = _target_slug(target)
    plat = resolve_host_platform() if platform_name is None else _validate_platform(platform_name)
    ext = ".exe" if plat.startswith("windows-") else ""
    return f"fractalpus-{slug}{ext}"


def sha256_file(path: Path | str) -> str:
    hasher = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def build_release_manifest(
    dist_dir: Path | str,
    version: str,
    *,
    commit_sha: str = "",
    platforms: Sequence[str] | None = None,
    targets: Sequence[str] | None = None,
    require_all: bool = False,
    use_installed_names: bool = False,
) -> NativeReleaseManifest:
    root = Path(dist_dir)
    if not version or not isinstance(version, str):
        raise ValueError("version must be a non-empty string")
    if not root.is_dir():
        raise ValueError(f"dist_dir does not exist or is not a directory: {root}")

    if targets is None:
        selected_targets = NATIVE_TARGETS
    else:
        selected_targets = tuple(_validate_target(t) for t in targets)

    if platforms is None:
        if use_installed_names:
            selected_platforms = (resolve_host_platform(),)
        else:
            selected_platforms = SUPPORTED_PLATFORMS
    else:
        selected_platforms = tuple(_validate_platform(p) for p in platforms)

    entries: list[PlatformBinaryEntry] = []
    missing: list[str] = []

    for plat in selected_platforms:
        for target in selected_targets:
            asset = asset_name_for(target, plat)
            installed = installed_binary_name(target, plat)
            lookup_name = installed if use_installed_names else asset
            candidate = root / lookup_name
            if not candidate.is_file():
                missing.append(f"{plat}/{target} ({lookup_name})")
                continue
            digest = sha256_file(candidate)
            size_bytes = candidate.stat().st_size
            abi_fmt = _detect_abi_format(candidate)
            entries.append(
                PlatformBinaryEntry(
                    target=target,
                    platform=plat,
                    asset_name=asset,
                    installed_name=installed,
                    sha256=digest,
                    size_bytes=size_bytes,
                    blood_version=BLOOD_TOOLCHAIN_VERSION,
                    abi_format=abi_fmt,
                )
            )

    if require_all and missing:
        raise ValueError(f"Missing required native assets: {', '.join(missing)}")
    if not entries:
        raise ValueError(f"No valid native binary assets found in {root}")

    return NativeReleaseManifest(
        schema_version=SCHEMA_VERSION,
        version=version,
        blood_toolchain_version=BLOOD_TOOLCHAIN_VERSION,
        generated_utc=_utc_now_iso(),
        commit_sha=commit_sha,
        entries=tuple(entries),
    )


def write_sha256sums(
    entries: Sequence[PlatformBinaryEntry] | Mapping[str, str],
    output_path: Path | str,
    *,
    use_installed_names: bool = False,
    include_dual_entries: bool = False,
) -> Path:
    pairs: dict[str, str] = {}

    if isinstance(entries, Mapping):
        for raw_name, raw_digest in entries.items():
            filename = _validate_safe_filename(str(raw_name))
            digest = _validate_sha256_hex(str(raw_digest), context=f"checksum for {filename}")
            if filename in pairs and not hmac.compare_digest(pairs[filename], digest):
                raise ValueError(f"Conflicting duplicate checksum for {filename!r}")
            pairs[filename] = digest
    else:
        for entry in entries:
            if include_dual_entries:
                raw_names: tuple[str, ...] = (entry.asset_name, entry.installed_name)
            else:
                raw_names = (entry.installed_name if use_installed_names else entry.asset_name,)
            for raw_name in raw_names:
                filename = _validate_safe_filename(raw_name)
                digest = _validate_sha256_hex(entry.sha256, context=f"checksum for {filename}")
                if filename in pairs and not hmac.compare_digest(pairs[filename], digest):
                    raise ValueError(f"Conflicting duplicate checksum for {filename!r}")
                pairs[filename] = digest

    if not pairs:
        raise ValueError("Cannot write SHA256SUMS with empty entries")

    lines = [f"{pairs[name]}  {name}\n" for name in sorted(pairs)]
    return _atomic_write_text(output_path, "".join(lines))


def refresh_dual_sha256sums(
    directory: Path | str,
    *,
    target: str,
    platform_name: str,
    sha256: str,
    include_prefixed_file: bool = True,
) -> dict[str, Any]:
    validated_target = _validate_target(target)
    validated_platform = _validate_platform(platform_name)
    digest = _validate_sha256_hex(sha256, context="sha256")
    asset_name = asset_name_for(validated_target, validated_platform)
    installed_name = installed_binary_name(validated_target, validated_platform)

    root = Path(directory)
    target_paths: list[Path] = [root / MAIN_RELEASE_SHA256SUMS_FILENAME]
    if include_prefixed_file:
        target_paths.append(root / SHA256SUMS_FILENAME)

    updated_files: list[str] = []
    for sums_path in target_paths:
        merged_pairs: dict[str, str] = {}
        if sums_path.is_file():
            try:
                existing = parse_sha256sums(sums_path)
            except (OSError, ValueError):
                existing = {}
            merged_pairs.update(existing)
        merged_pairs[asset_name] = digest
        merged_pairs[installed_name] = digest
        write_sha256sums(merged_pairs, sums_path)
        updated_files.append(str(sums_path))

    return {
        "ok": True,
        "directory": str(directory),
        "asset_name": asset_name,
        "installed_name": installed_name,
        "sha256": digest,
        "updated_files": updated_files,
    }


_SLOT_LOCKS_GUARD = threading.Lock()
_SLOT_THREAD_LOCKS: dict[str, threading.RLock] = {}
SLOT_LOCK_FILENAME: str = ".fractalpus-native-manifest.lock"


def _get_slot_thread_lock(slot_dir: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(slot_dir)))
    with _SLOT_LOCKS_GUARD:
        lock = _SLOT_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SLOT_THREAD_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def slot_manifest_lock(
    slot_dir: Path | str,
    *,
    timeout_seconds: float = 30.0,
) -> Iterator[Path]:
    """Acquire an in-process and cross-process advisory lock for a native binary slot."""
    root = Path(slot_dir)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / SLOT_LOCK_FILENAME
    tlock = _get_slot_thread_lock(root)
    with tlock:
        fh = lock_path.open("a+b")
        locked = False
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        try:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring slot manifest lock: {lock_path}"
                        )
                    time.sleep(0.02)
            yield lock_path
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass


def generate_manifest_generation_id() -> str:
    """Return a unique, monotonically ordered generation identifier."""
    stamp = _dt.datetime.now(tz=_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"gen-{stamp}-{secrets.token_hex(6)}"


def atomic_cocommit_slot_manifests(
    slot_dir: Path | str,
    *,
    target: str,
    platform_name: str,
    sha256: str | None = None,
    version: str = "0.0.0",
    commit_sha: str = "",
    generation_id: str | None = None,
    include_prefixed_sums: bool = True,
    include_main_sums: bool = True,
    extra_entries: Mapping[str, str] | None = None,
    binary_path: Path | str | None = None,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Atomically co-commit SHA256SUMS and unified manifest for a slot under a per-slot lock.

    Computes the actual SHA-256 of the binary in ``slot_dir`` when present, assigns a
    matching ``generation_id``, and atomically replaces both sums files and
    ``fractalpus-native-unified-manifest.json`` via temp-file + ``os.replace``.
    """
    validated_target = _validate_target(target)
    validated_platform = _validate_platform(platform_name)
    asset_name = asset_name_for(validated_target, validated_platform)
    installed_name = installed_binary_name(validated_target, validated_platform)
    root = Path(slot_dir)
    bin_candidate = Path(binary_path) if binary_path is not None else root / installed_name
    if binary_path is None and not bin_candidate.is_file():
        asset_candidate = root / asset_name
        if asset_candidate.is_file():
            bin_candidate = asset_candidate
    gen_id = (generation_id or "").strip() or generate_manifest_generation_id()

    with slot_manifest_lock(root, timeout_seconds=timeout_seconds):
        size_bytes = 0
        abi_fmt = ""
        if bin_candidate.is_file():
            digest = sha256_file(bin_candidate)
            size_bytes = bin_candidate.stat().st_size
            abi_fmt = _detect_abi_format(bin_candidate)
        elif sha256 is not None:
            digest = _validate_sha256_hex(sha256, context="sha256")
        else:
            raise ValueError(
                f"Cannot co-commit slot manifests without existing binary or sha256: {bin_candidate}"
            )

        sums_targets: list[Path] = []
        if include_prefixed_sums:
            sums_targets.append(root / SHA256SUMS_FILENAME)
        if include_main_sums:
            sums_targets.append(root / MAIN_RELEASE_SHA256SUMS_FILENAME)

        updated_sums_files: list[str] = []
        for sums_path in sums_targets:
            merged_pairs: dict[str, str] = {}
            if sums_path.is_file():
                try:
                    existing = parse_sha256sums(sums_path)
                except (OSError, ValueError):
                    existing = {}
                merged_pairs.update(existing)
            merged_pairs[asset_name] = digest
            merged_pairs[installed_name] = digest
            if extra_entries:
                for extra_name, extra_digest in extra_entries.items():
                    merged_pairs[_validate_safe_filename(str(extra_name))] = _validate_sha256_hex(
                        str(extra_digest), context=f"checksum for {extra_name}"
                    )
            write_sha256sums(merged_pairs, sums_path)
            updated_sums_files.append(str(sums_path))

        manifest_path = root / UNIFIED_MANIFEST_FILENAME
        existing_entries: list[PlatformBinaryEntry] = []
        if manifest_path.is_file():
            try:
                old_manifest = NativeReleaseManifest.load_json(manifest_path)
                existing_entries = [
                    e
                    for e in old_manifest.entries
                    if not (e.target == validated_target and e.platform == validated_platform)
                ]
            except (OSError, ValueError):
                existing_entries = []

        new_entry = PlatformBinaryEntry(
            target=validated_target,
            platform=validated_platform,
            asset_name=asset_name,
            installed_name=installed_name,
            sha256=digest,
            size_bytes=size_bytes,
            blood_version=BLOOD_TOOLCHAIN_VERSION,
            abi_format=abi_fmt,
        )
        manifest = NativeReleaseManifest(
            schema_version=SCHEMA_VERSION,
            version=version,
            blood_toolchain_version=BLOOD_TOOLCHAIN_VERSION,
            generated_utc=_utc_now_iso(),
            commit_sha=commit_sha,
            entries=(*existing_entries, new_entry),
            generation_id=gen_id,
        )
        manifest.write_json(manifest_path)

    return {
        "ok": True,
        "slot": str(root),
        "generation_id": gen_id,
        "target": validated_target,
        "platform": validated_platform,
        "asset_name": asset_name,
        "installed_name": installed_name,
        "sha256": digest,
        "size_bytes": size_bytes,
        "updated_sums_files": updated_sums_files,
        "manifest_path": str(manifest_path),
    }


def sync_native_directory_bundle(
    target_dir: Path | str,
    *,
    source_binary: Path | str | None = None,
    target: str = UNIFIED_BINARY_TARGET,
    platform_name: str | None = None,
    version: str = "0.0.0",
    commit_sha: str = "",
    generation_id: str | None = None,
    extra_entries: Mapping[str, str] | None = None,
    verify: bool = True,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Atomically install/sync a native binary together with dual SHA256SUMS and unified manifest.

    Co-commits ``SHA256SUMS.txt``, ``fractalpus-native-SHA256SUMS.txt``, and
    ``fractalpus-native-unified-manifest.json`` under the per-slot advisory lock,
    and optionally verifies the resulting bundle fail-closed.
    """
    validated_target = _validate_target(target)
    validated_platform = (
        resolve_host_platform()
        if platform_name is None
        else _validate_platform(platform_name)
    )
    installed_name = installed_binary_name(validated_target, validated_platform)
    root = Path(target_dir)
    root.mkdir(parents=True, exist_ok=True)
    dest_binary = root / installed_name

    if source_binary is not None:
        src_path = Path(source_binary)
        if not src_path.is_file():
            return {
                "ok": False,
                "verified": False,
                "tampered": False,
                "slot": str(root),
                "target": validated_target,
                "platform": validated_platform,
                "binary_path": str(dest_binary),
                "reason": "source_binary_absent",
            }
        try:
            is_same = src_path.resolve() == dest_binary.resolve()
        except OSError:
            is_same = False
        if not is_same:
            import shutil

            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{installed_name}.", suffix=".tmp", dir=str(root)
            )
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                shutil.copy2(src_path, tmp_path)
                if os.name != "nt":
                    os.chmod(tmp_path, 0o755)
                try:
                    atomic_replace_with_retry(tmp_path, dest_binary)
                except OSError:
                    aside = root / f"{installed_name}.old.{os.getpid()}.{secrets.token_hex(4)}"
                    if dest_binary.exists():
                        atomic_replace_with_retry(dest_binary, aside)
                    try:
                        atomic_replace_with_retry(tmp_path, dest_binary)
                    except Exception:
                        if aside.exists() and not dest_binary.exists():
                            try:
                                atomic_replace_with_retry(aside, dest_binary)
                            except OSError:
                                pass
                        raise
                    try:
                        aside.unlink(missing_ok=True)
                    except OSError:
                        pass
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    receipt = atomic_cocommit_slot_manifests(
        root,
        target=validated_target,
        platform_name=validated_platform,
        version=version,
        commit_sha=commit_sha,
        generation_id=generation_id,
        include_prefixed_sums=True,
        include_main_sums=True,
        extra_entries=extra_entries,
        binary_path=dest_binary if dest_binary.is_file() else None,
        timeout_seconds=timeout_seconds,
    )

    verified = True
    tampered = False
    reason = "ok"
    verification: dict[str, Any] = {}
    if verify:
        sums_main = root / MAIN_RELEASE_SHA256SUMS_FILENAME
        sums_prefixed = root / SHA256SUMS_FILENAME
        manifest_path = Path(receipt["manifest_path"])
        bin_vr = verify_binary_sha256(
            dest_binary if dest_binary.is_file() else (root / receipt["asset_name"]),
            sha256sums_path=sums_prefixed,
            fallback_sha256sums_path=sums_main,
            manifest_path=manifest_path,
            target=validated_target,
            platform_name=validated_platform,
        )
        dir_results = verify_manifest_directory(
            root,
            sums_filename=SHA256SUMS_FILENAME,
            manifest_filename=manifest_path.name,
            require_manifest=True,
        )
        main_dir_results = verify_manifest_directory(
            root,
            sums_filename=MAIN_RELEASE_SHA256SUMS_FILENAME,
            manifest_filename=manifest_path.name,
            require_manifest=True,
        )
        verification = {
            "binary": bin_vr.to_dict(),
            "prefixed_sums_dir": {k: v.to_dict() for k, v in dir_results.items()},
            "main_sums_dir": {k: v.to_dict() for k, v in main_dir_results.items()},
        }
        all_prefixed_ok = bool(dir_results) and all(v.verified for v in dir_results.values())
        all_main_ok = bool(main_dir_results) and all(v.verified for v in main_dir_results.values())
        verified = bool(bin_vr.verified and all_prefixed_ok and all_main_ok)
        tampered = bool(
            bin_vr.tampered
            or any(v.tampered for v in dir_results.values())
            or any(v.tampered for v in main_dir_results.values())
        )
        if not verified:
            reason = (
                bin_vr.reason
                if not bin_vr.verified
                else (
                    next((v.reason for v in dir_results.values() if not v.verified), None)
                    or next((v.reason for v in main_dir_results.values() if not v.verified), None)
                    or "verification_failed"
                )
            )

    return {
        "ok": verified,
        "verified": verified,
        "tampered": tampered,
        "reason": reason,
        "slot": receipt["slot"],
        "generation_id": receipt["generation_id"],
        "target": receipt["target"],
        "platform": receipt["platform"],
        "asset_name": receipt["asset_name"],
        "installed_name": receipt["installed_name"],
        "binary_path": str(dest_binary),
        "sha256": receipt["sha256"],
        "size_bytes": receipt["size_bytes"],
        "sums_paths": receipt["updated_sums_files"],
        "manifest_path": receipt["manifest_path"],
        "verification": verification,
    }


def _dedupe_paths(paths: Sequence[Path]) -> tuple[Path, ...]:
    deduped: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        key = os.path.normcase(os.path.abspath(str(path)))
        if key not in seen:
            seen.add(key)
            deduped.append(path)
    return tuple(deduped)


def discover_native_sync_locations(
    *,
    home_dir: Path | str | None = None,
    python_prefix: Path | str | None = None,
    plugin_root: Path | str | None = None,
    repo_root: Path | str | None = None,
    extra_dirs: Sequence[Path | str] | None = None,
) -> tuple[Path, ...]:
    """Dynamically discover all standard host locations for native binaries.

    Includes:
    - ``~/.local/bin``
    - active Python prefix ``Scripts`` (Windows) or ``bin`` (POSIX) directory
    - plugin ``.ops/native``
    - repo ``.ops/native``
    """
    home = Path(home_dir) if home_dir is not None else Path.home()
    prefix = Path(python_prefix) if python_prefix is not None else Path(sys.prefix)
    prefix_bin_name = "Scripts" if os.name == "nt" else "bin"

    candidates: list[Path] = [
        home / ".local" / "bin",
        prefix / prefix_bin_name,
    ]

    if python_prefix is None and sys.executable:
        exec_dir = Path(sys.executable).resolve().parent
        candidates.append(exec_dir)

    if plugin_root is not None:
        candidates.append(Path(plugin_root) / ".ops" / "native")
    else:
        env_plugin = os.environ.get("FRACTALPUS_PLUGIN_DIR", "").strip()
        if env_plugin:
            candidates.append(Path(env_plugin) / ".ops" / "native")
        else:
            candidates.append(
                home / ".gemini" / "config" / "plugins" / "fractalpus" / ".ops" / "native"
            )

    if repo_root is not None:
        candidates.append(Path(repo_root) / ".ops" / "native")
    else:
        candidates.append(Path.cwd() / ".ops" / "native")

    if extra_dirs:
        for extra in extra_dirs:
            candidates.append(Path(extra))

    return _dedupe_paths(candidates)


def refresh_native_sha256sums_atomic(
    directory: Path | str,
    *,
    target: str = UNIFIED_BINARY_TARGET,
    platform_name: str | None = None,
    sha256: str | None = None,
    binary_path: Path | str | None = None,
    extra_entries: Mapping[str, str] | None = None,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Atomically refresh ``fractalpus-native-SHA256SUMS.txt`` via ``fractalpus.fs_atomic``."""
    validated_target = _validate_target(target)
    validated_platform = (
        resolve_host_platform()
        if platform_name is None
        else _validate_platform(platform_name)
    )
    asset_name = asset_name_for(validated_target, validated_platform)
    installed_name = installed_binary_name(validated_target, validated_platform)
    root = Path(directory)
    sums_path = root / SHA256SUMS_FILENAME

    bin_candidate = Path(binary_path) if binary_path is not None else root / installed_name
    if binary_path is None and not bin_candidate.is_file():
        asset_candidate = root / asset_name
        if asset_candidate.is_file():
            bin_candidate = asset_candidate

    with slot_manifest_lock(root, timeout_seconds=timeout_seconds):
        if bin_candidate.is_file():
            digest = sha256_file(bin_candidate)
        elif sha256 is not None:
            digest = _validate_sha256_hex(sha256, context="sha256")
        else:
            raise ValueError(
                f"Cannot refresh {SHA256SUMS_FILENAME} without binary or sha256: {bin_candidate}"
            )

        merged_pairs: dict[str, str] = {}
        if sums_path.is_file():
            try:
                existing = parse_sha256sums(sums_path)
            except (OSError, ValueError):
                existing = {}
            merged_pairs.update(existing)

        merged_pairs[asset_name] = digest
        merged_pairs[installed_name] = digest
        if extra_entries:
            for extra_name, extra_digest in extra_entries.items():
                merged_pairs[_validate_safe_filename(str(extra_name))] = _validate_sha256_hex(
                    str(extra_digest), context=f"checksum for {extra_name}"
                )

        content = "".join(f"{merged_pairs[name]}  {name}\n" for name in sorted(merged_pairs))
        _fs_atomic_write_text(sums_path, content, encoding="utf-8")

    return {
        "ok": True,
        "directory": str(root),
        "sums_path": str(sums_path),
        "asset_name": asset_name,
        "installed_name": installed_name,
        "sha256": digest,
        "entries": dict(merged_pairs),
    }


def sync_native_binary_all_locations(
    source_binary: Path | str,
    *,
    target: str = UNIFIED_BINARY_TARGET,
    platform_name: str | None = None,
    locations: Sequence[Path | str] | None = None,
    home_dir: Path | str | None = None,
    python_prefix: Path | str | None = None,
    plugin_root: Path | str | None = None,
    repo_root: Path | str | None = None,
    extra_dirs: Sequence[Path | str] | None = None,
    version: str = "0.0.0",
    commit_sha: str = "",
    generation_id: str | None = None,
    verify: bool = True,
    create_missing: bool = True,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Sync a native binary across all host locations and atomically refresh SHA256SUMS.

    Updates ``~/.local/bin``, active Python prefix ``bin``/``Scripts``, plugin
    ``.ops/native``, and repo ``.ops/native`` (or an explicit ``locations`` list),
    ensuring identical SHA-256 digests and consistent
    ``fractalpus-native-SHA256SUMS.txt`` files across every synced location.
    """
    src_path = Path(source_binary)
    if not src_path.is_file():
        return {
            "ok": False,
            "reason": "source_binary_absent",
            "source_binary": str(src_path),
            "source_sha256": None,
            "generation_id": None,
            "sha256_consistent": False,
            "synced_count": 0,
            "skipped_count": 0,
            "failed_count": 0,
            "locations_synced": [],
            "locations_skipped": [],
            "locations_failed": [],
            "results": {},
        }

    validated_target = _validate_target(target)
    validated_platform = (
        resolve_host_platform()
        if platform_name is None
        else _validate_platform(platform_name)
    )
    source_sha256 = sha256_file(src_path)
    gen_id = (generation_id or "").strip() or generate_manifest_generation_id()

    if locations is not None:
        target_dirs = _dedupe_paths([Path(loc) for loc in locations])
    else:
        target_dirs = discover_native_sync_locations(
            home_dir=home_dir,
            python_prefix=python_prefix,
            plugin_root=plugin_root,
            repo_root=repo_root,
            extra_dirs=extra_dirs,
        )

    results: dict[str, dict[str, Any]] = {}
    locations_synced: list[str] = []
    locations_skipped: list[str] = []
    locations_failed: list[str] = []

    for loc in target_dirs:
        loc_key = str(loc)
        if not create_missing and not loc.exists():
            results[loc_key] = {
                "ok": True,
                "status": "skipped",
                "reason": "location_absent",
                "slot": loc_key,
            }
            locations_skipped.append(loc_key)
            continue
        if loc.exists() and not loc.is_dir():
            results[loc_key] = {
                "ok": False,
                "status": "failed",
                "reason": "location_not_directory",
                "slot": loc_key,
            }
            locations_failed.append(loc_key)
            continue
        try:
            bundle = sync_native_directory_bundle(
                loc,
                source_binary=src_path,
                target=validated_target,
                platform_name=validated_platform,
                version=version,
                commit_sha=commit_sha,
                generation_id=gen_id,
                verify=verify,
                timeout_seconds=timeout_seconds,
            )
            sums_refresh = refresh_native_sha256sums_atomic(
                loc,
                target=validated_target,
                platform_name=validated_platform,
                sha256=bundle.get("sha256") or source_sha256,
                binary_path=Path(bundle["binary_path"]),
                timeout_seconds=timeout_seconds,
            )
            bundle["prefixed_sums_refreshed"] = bool(sums_refresh.get("ok"))
            bundle["prefixed_sums_path"] = sums_refresh.get("sums_path")
            bundle["status"] = "synced" if bundle.get("ok") else "failed"
            results[loc_key] = bundle
            if bundle.get("ok") and hmac.compare_digest(
                str(bundle.get("sha256") or ""), source_sha256
            ):
                locations_synced.append(loc_key)
            else:
                locations_failed.append(loc_key)
        except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
            results[loc_key] = {
                "ok": False,
                "status": "failed",
                "reason": f"sync_error:{type(exc).__name__}:{exc}",
                "slot": loc_key,
            }
            locations_failed.append(loc_key)

    sha256_consistent = bool(locations_synced) and all(
        hmac.compare_digest(str(results[k].get("sha256") or ""), source_sha256)
        for k in locations_synced
    )
    all_ok = not locations_failed and bool(locations_synced) and sha256_consistent
    return {
        "ok": all_ok,
        "reason": "ok" if all_ok else ("partial_or_failed" if locations_failed else "no_locations_synced"),
        "source_binary": str(src_path),
        "source_sha256": source_sha256,
        "generation_id": gen_id,
        "target": validated_target,
        "platform": validated_platform,
        "sha256_consistent": sha256_consistent,
        "synced_count": len(locations_synced),
        "skipped_count": len(locations_skipped),
        "failed_count": len(locations_failed),
        "locations_synced": locations_synced,
        "locations_skipped": locations_skipped,
        "locations_failed": locations_failed,
        "results": results,
    }



# ---------------------------------------------------------------------------
# Cellular Blood Crate Auto-Discovery & Build-Time Registry Synthesis Engine
# ---------------------------------------------------------------------------

CELLULAR_REGISTRY_BEGIN_MARKER: str = "// BEGIN:CELLULAR_CRATE_REGISTRY"
CELLULAR_REGISTRY_END_MARKER: str = "// END:CELLULAR_CRATE_REGISTRY"
CELLULAR_DISCOVERY_SKIP_DIRS: frozenset[str] = frozenset(
    {".git", "target", ".blood", "build", "__pycache__", "node_modules", ".venv", "venv"}
)
CRATE_METADATA_FILENAMES: tuple[str, ...] = ("crate.registry.json", "blood_crate.json")

_BLOOD_PKG_NAME_RE = re.compile(r'\bname\s*:\s*"([^"]+)"')
_BLOOD_PKG_VERSION_RE = re.compile(r'\bversion\s*:\s*"([^"]+)"')
_BLOOD_PKG_ENTRY_RE = re.compile(r'\bentry\s*:\s*"([^"]+)"')
_BLOOD_PKG_CAPS_RE = re.compile(r"\bcaps\s*:\s*\[([^\]]*)\]", re.DOTALL)
_BLOOD_PKG_ALLOW_FFI_RE = re.compile(r"\ballow_ffi\s*:\s*(true|false)\b")
_BLOOD_QUOTED_STR_RE = re.compile(r'"([^"]+)"')


@dataclasses.dataclass(frozen=True)
class BloodCrateDescriptor:
    rel_path: str
    name: str
    version: str
    entry: str
    caps: tuple[str, ...]
    allow_ffi: bool
    include_in_workspace: bool
    include_in_cli_deps: bool
    subcommand: str | None = None
    smoke_fn: str | None = None
    smoke_args: tuple[str, ...] = ("--version",)
    linked_module: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "name": self.name,
            "version": self.version,
            "entry": self.entry,
            "caps": list(self.caps),
            "allow_ffi": self.allow_ffi,
            "include_in_workspace": self.include_in_workspace,
            "include_in_cli_deps": self.include_in_cli_deps,
            "subcommand": self.subcommand,
            "smoke_fn": self.smoke_fn,
            "smoke_args": list(self.smoke_args),
            "linked_module": self.linked_module,
        }


@dataclasses.dataclass(frozen=True)
class BloodRegistrySyncResult:
    native_root: str
    in_sync: bool
    written: bool
    discovered_crates: tuple[str, ...]
    drifted_files: tuple[str, ...]
    updated_files: tuple[str, ...]
    missing_by_file: dict[str, list[str]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "native_root": self.native_root,
            "in_sync": self.in_sync,
            "written": self.written,
            "discovered_crates": list(self.discovered_crates),
            "drifted_files": list(self.drifted_files),
            "updated_files": list(self.updated_files),
            "missing_by_file": {k: list(v) for k, v in self.missing_by_file.items()},
        }


def _parse_package_blood(text: str) -> dict[str, Any]:
    name_m = _BLOOD_PKG_NAME_RE.search(text)
    version_m = _BLOOD_PKG_VERSION_RE.search(text)
    entry_m = _BLOOD_PKG_ENTRY_RE.search(text)
    caps_m = _BLOOD_PKG_CAPS_RE.search(text)
    ffi_m = _BLOOD_PKG_ALLOW_FFI_RE.search(text)
    caps: tuple[str, ...] = ()
    if caps_m:
        caps = tuple(
            tok.strip().strip('"')
            for tok in caps_m.group(1).split(",")
            if tok.strip()
        )
    return {
        "name": name_m.group(1) if name_m else "",
        "version": version_m.group(1) if version_m else "0.1.0",
        "entry": entry_m.group(1) if entry_m else "main.blood",
        "caps": caps,
        "allow_ffi": (ffi_m.group(1) == "true") if ffi_m else False,
    }


def _load_crate_metadata(crate_dir: Path) -> dict[str, Any]:
    for filename in CRATE_METADATA_FILENAMES:
        meta_path = crate_dir / filename
        if meta_path.is_file():
            try:
                raw = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
            except (OSError, json.JSONDecodeError):
                return {}
    return {}


def _has_ancestor_package_blood(crate_dir: Path, root: Path) -> bool:
    parent = crate_dir.parent
    while parent != root and parent != parent.parent:
        if (parent / "package.blood").is_file():
            return True
        parent = parent.parent
    return False


def discover_blood_crates(native_root: Path | str) -> tuple[BloodCrateDescriptor, ...]:
    root = Path(native_root)
    if not root.is_dir():
        return ()

    root_resolved = root.resolve()
    discovered: list[BloodCrateDescriptor] = []

    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".") and d not in CELLULAR_DISCOVERY_SKIP_DIRS
        )
        current = Path(dirpath)
        if current == root_resolved:
            continue
        if "package.blood" not in filenames:
            continue

        rel_path = current.relative_to(root_resolved).as_posix()
        pkg_text = (current / "package.blood").read_text(encoding="utf-8")
        pkg = _parse_package_blood(pkg_text)
        name = pkg["name"] or current.name
        meta = _load_crate_metadata(current)

        allow_ffi = (
            bool(meta["allow_ffi"]) if "allow_ffi" in meta else bool(pkg["allow_ffi"])
        )
        include_in_workspace = (
            bool(meta["include_in_workspace"])
            if "include_in_workspace" in meta
            else True
        )
        if "cli_dep" in meta:
            include_in_cli_deps = bool(meta["cli_dep"])
        elif rel_path == "cli" or _has_ancestor_package_blood(current, root_resolved):
            include_in_cli_deps = False
        else:
            include_in_cli_deps = True

        subcommand = meta.get("subcommand")
        if not isinstance(subcommand, str) or not subcommand.strip():
            subcommand = None
        else:
            subcommand = subcommand.strip()

        smoke_fn = meta.get("smoke_fn")
        if not isinstance(smoke_fn, str) or not smoke_fn.strip():
            smoke_fn = None
        else:
            smoke_fn = smoke_fn.strip()

        raw_smoke_args = meta.get("smoke_args")
        if isinstance(raw_smoke_args, list) and all(
            isinstance(a, str) for a in raw_smoke_args
        ):
            smoke_args: tuple[str, ...] = tuple(raw_smoke_args)
        else:
            smoke_args = ("--version",)

        linked_module = meta.get("linked_module")
        if not isinstance(linked_module, str) or not linked_module.strip():
            linked_module = None
        else:
            linked_module = linked_module.strip()

        discovered.append(
            BloodCrateDescriptor(
                rel_path=rel_path,
                name=name,
                version=pkg["version"],
                entry=pkg["entry"],
                caps=pkg["caps"],
                allow_ffi=allow_ffi,
                include_in_workspace=include_in_workspace,
                include_in_cli_deps=include_in_cli_deps,
                subcommand=subcommand,
                smoke_fn=smoke_fn,
                smoke_args=smoke_args,
                linked_module=linked_module,
            )
        )

    discovered.sort(key=lambda c: c.rel_path)
    return tuple(discovered)


def _sync_workspace_blood(
    text: str, crates: Sequence[BloodCrateDescriptor]
) -> tuple[str, list[str]]:
    members_re = re.compile(r"(\bmembers\s*:\s*\[)([^\]]*)(\])", re.DOTALL)
    match = members_re.search(text)
    if not match:
        return text, []

    existing = set(_BLOOD_QUOTED_STR_RE.findall(match.group(2)))
    missing = sorted(
        c.rel_path
        for c in crates
        if c.include_in_workspace and c.rel_path not in existing
    )
    if not missing:
        return text, []

    body = match.group(2)
    additions = "".join(f'    "{rel}",\n' for rel in missing)
    if body.endswith("\n"):
        new_body = body + additions
    elif body.strip():
        sep = "," if not body.rstrip().endswith(",") else ""
        new_body = f"{body}{sep}\n{additions}"
    else:
        new_body = "\n" + additions

    updated = text[: match.start(2)] + new_body + text[match.end(2) :]
    return updated, missing


def _format_cli_dep_line(crate: BloodCrateDescriptor) -> str:
    caps_formatted = ", ".join(crate.caps)
    ffi_suffix = ", allow_ffi: true" if crate.allow_ffi else ""
    return (
        f'Dep {{ name: "{crate.name}", source: .Path {{ path: "../{crate.rel_path}" }}, '
        f"caps: [{caps_formatted}]{ffi_suffix} }}"
    )


def _sync_cli_package_blood(
    text: str, crates: Sequence[BloodCrateDescriptor]
) -> tuple[str, list[str]]:
    deps_re = re.compile(r"(\bdeps\s*:\s*\[)([^\]]*)(\])", re.DOTALL)
    match = deps_re.search(text)
    if not match:
        return text, []

    deps_body = match.group(2)
    missing_crates: list[BloodCrateDescriptor] = []
    for crate in crates:
        if not crate.include_in_cli_deps:
            continue
        if f'name: "{crate.name}"' not in deps_body and f'"../{crate.rel_path}"' not in deps_body:
            missing_crates.append(crate)

    if not missing_crates:
        return text, []

    missing_names = [c.name for c in missing_crates]
    additions = "".join(f"    {_format_cli_dep_line(c)},\n" for c in missing_crates)
    if deps_body.endswith("\n"):
        new_body = deps_body + additions
    elif deps_body.strip():
        sep = "," if not deps_body.rstrip().endswith(",") else ""
        new_body = f"{deps_body}{sep}\n{additions}"
    else:
        new_body = "\n" + additions

    updated = text[: match.start(2)] + new_body + text[match.end(2) :]
    return updated, missing_names


def _sync_cli_main_blood(
    text: str, crates: Sequence[BloodCrateDescriptor]
) -> tuple[str, list[str]]:
    missing: list[str] = []
    lines: list[str] = []

    for crate in crates:
        needs_sub = bool(crate.subcommand and f'"{crate.subcommand}"' not in text)
        needs_smoke = bool(crate.smoke_fn and crate.smoke_fn not in text)
        if not needs_sub and not needs_smoke:
            continue
        if needs_sub and crate.subcommand:
            missing.append(crate.subcommand)
            lines.append(
                f'// route: "{crate.subcommand}" -> {crate.name} ({crate.rel_path})'
            )
        if needs_smoke and crate.smoke_fn:
            if not needs_sub:
                missing.append(crate.smoke_fn)
            args_str = " ".join(crate.smoke_args)
            lines.append(
                f"// smoke: {crate.smoke_fn}({args_str}) -> {crate.name}"
            )

    if not lines:
        return text, []

    block = "\n".join(
        [CELLULAR_REGISTRY_BEGIN_MARKER, *lines, CELLULAR_REGISTRY_END_MARKER]
    )
    marker_re = re.compile(
        re.escape(CELLULAR_REGISTRY_BEGIN_MARKER)
        + r".*?"
        + re.escape(CELLULAR_REGISTRY_END_MARKER),
        re.DOTALL,
    )
    if marker_re.search(text):
        updated = marker_re.sub(block, text, count=1)
    else:
        sep = "\n\n" if text and not text.endswith("\n\n") else ("\n" if text and not text.endswith("\n") else "")
        updated = f"{text}{sep}{block}\n"
    return updated, missing


def _sync_cli_tests_blood(
    text: str, crates: Sequence[BloodCrateDescriptor]
) -> tuple[str, list[str]]:
    missing: list[str] = []
    additions: list[str] = []

    for crate in crates:
        if crate.linked_module and crate.linked_module not in text:
            missing.append(crate.linked_module)
            additions.append(
                f'// assert_valid_health & assert_valid_capabilities: "{crate.linked_module}"'
            )
        if crate.subcommand and crate.subcommand not in text:
            missing.append(crate.subcommand)
            additions.append(
                f'// assert_valid_capabilities: "{crate.subcommand}"'
            )

    if not additions:
        return text, []

    block = "\n".join(
        [CELLULAR_REGISTRY_BEGIN_MARKER, *additions, CELLULAR_REGISTRY_END_MARKER]
    )
    marker_re = re.compile(
        re.escape(CELLULAR_REGISTRY_BEGIN_MARKER)
        + r".*?"
        + re.escape(CELLULAR_REGISTRY_END_MARKER),
        re.DOTALL,
    )
    if marker_re.search(text):
        updated = marker_re.sub(block, text, count=1)
    else:
        sep = "\n\n" if text and not text.endswith("\n\n") else ("\n" if text and not text.endswith("\n") else "")
        updated = f"{text}{sep}{block}\n"
    return updated, missing


def synthesize_blood_registries(
    native_root: Path | str, *, write: bool = False
) -> BloodRegistrySyncResult:
    root = Path(native_root)
    crates = discover_blood_crates(root)
    discovered_names = tuple(c.rel_path for c in crates)

    targets = (
        ("workspace.blood", _sync_workspace_blood),
        ("cli/package.blood", _sync_cli_package_blood),
        ("cli/main.blood", _sync_cli_main_blood),
        ("cli/cli_tests.blood", _sync_cli_tests_blood),
    )

    drifted_files: list[str] = []
    updated_files: list[str] = []
    missing_by_file: dict[str, list[str]] = {}

    for rel_file, sync_fn in targets:
        target_path = root / rel_file
        if not target_path.is_file():
            continue
        original = target_path.read_text(encoding="utf-8")
        new_text, missing = sync_fn(original, crates)
        if missing:
            drifted_files.append(rel_file)
            missing_by_file[rel_file] = missing
            if write and new_text != original:
                _atomic_write_text(target_path, new_text)
                updated_files.append(rel_file)

    written = bool(updated_files)
    in_sync = True if write else not drifted_files
    result = BloodRegistrySyncResult(
        native_root=str(root),
        in_sync=in_sync,
        written=written,
        discovered_crates=discovered_names,
        drifted_files=tuple(drifted_files),
        updated_files=tuple(updated_files),
        missing_by_file=missing_by_file,
    )
    _emit_manifest_decision_effect(
        effective=written or not drifted_files,
        before=f"blood_registry_sync:{'drifted' if drifted_files else 'clean'}",
        after=f"blood_registry_sync:{'synced' if in_sync else 'drifted'}",
        receipt_id=f"blood_registry_sync:{len(discovered_names)}:{int(written)}",
        detail={
            "discovered_count": len(discovered_names),
            "drifted_files": list(drifted_files),
            "updated_files": list(updated_files),
            "write": write,
        },
    )
    return result


def check_blood_registry_drift(native_root: Path | str) -> BloodRegistrySyncResult:
    return synthesize_blood_registries(native_root, write=False)


def resolve_discovered_crate_domains(
    native_root: Path | str | None = None,
) -> dict[str, str]:
    domains = dict(DOMAIN_SUBCOMMAND_MAP)
    if native_root is None:
        return domains
    for crate in discover_blood_crates(native_root):
        if crate.subcommand:
            sub = crate.subcommand.strip().lower()
            domains[crate.name.strip().lower()] = sub
            domains[crate.rel_path.strip().lower()] = sub
            domains[sub] = sub
    return domains


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate or verify Fractalpus native release matrix manifest and SHA256SUMS."
    )
    parser.add_argument("--dist-dir", required=True, help="Directory containing native binaries")
    parser.add_argument("--version", default="", help="Release version string (required for generate)")
    parser.add_argument("--commit-sha", default="", help="Git commit SHA for the release")
    parser.add_argument(
        "--require-all",
        action="store_true",
        help="Fail if any supported platform/target binary is missing",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify existing manifest and SHA256SUMS without regenerating",
    )
    parser.add_argument(
        "--sync-all",
        action="store_true",
        help="Sync --source-binary across all discovered host native binary locations",
    )
    parser.add_argument(
        "--source-binary",
        default="",
        help="Path to native binary to sync when --sync-all is specified",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(list(argv) if argv is not None else None)

    dist_dir = Path(args.dist_dir)
    if args.sync_all:
        src = Path(args.source_binary) if args.source_binary else (dist_dir / installed_binary_name(UNIFIED_BINARY_TARGET))
        sync_res = sync_native_binary_all_locations(
            src,
            version=args.version or "0.0.0",
            commit_sha=args.commit_sha,
            repo_root=Path.cwd(),
        )
        if args.json:
            print(json.dumps(sync_res, indent=2))
        else:
            print(
                f"Synced {sync_res['synced_count']} location(s), "
                f"skipped {sync_res['skipped_count']}, failed {sync_res['failed_count']}"
            )
        return 0 if sync_res.get("ok") else 1
    if args.verify_only:
        results = verify_manifest_directory(dist_dir)
        all_ok = bool(results) and all(r.verified for r in results.values())
        payload = {
            "ok": all_ok,
            "mode": "verify",
            "dist_dir": str(dist_dir),
            "results": {k: v.to_dict() for k, v in results.items()},
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for name, res in results.items():
                status = "OK" if res.verified else f"FAIL ({res.reason})"
                print(f"{name}: {status}")
        return 0 if all_ok else 1

    if not args.version:
        print("Error: --version is required in generate mode", file=sys.stderr)
        return 1

    try:
        manifest = build_release_manifest(
            dist_dir,
            args.version,
            commit_sha=args.commit_sha,
            require_all=args.require_all,
        )
        manifest_path = manifest.write_json(dist_dir / MANIFEST_FILENAME)
        sums_path = write_sha256sums(manifest.entries, dist_dir / SHA256SUMS_FILENAME)
    except Exception as exc:
        if args.json:
            print(
                json.dumps(
                    {"ok": False, "mode": "generate", "error": str(exc)}, indent=2
                )
            )
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    results = verify_manifest_directory(dist_dir)
    all_ok = bool(results) and all(r.verified for r in results.values())
    payload = {
        "ok": all_ok,
        "mode": "generate",
        "dist_dir": str(dist_dir),
        "manifest_path": str(manifest_path),
        "sha256sums_path": str(sums_path),
        "entries": len(manifest.entries),
        "results": {k: v.to_dict() for k, v in results.items()},
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Generated {manifest_path} and {sums_path} ({len(manifest.entries)} entries)")
        for name, res in results.items():
            status = "OK" if res.verified else f"FAIL ({res.reason})"
            print(f"{name}: {status}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
