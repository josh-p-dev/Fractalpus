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
import math
import os
import platform as _platform
import re
import secrets
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from fractalpus.fs_atomic import atomic_replace_with_retry
from fractalpus.fs_atomic import atomic_write_text as _fs_atomic_write_text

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
ALLOWED_TRUSTED_RECEIPT_KINDS: frozenset[str] = frozenset(
    {
        "native_build",
        "native_build_receipt",
        "native_upgrade",
        "native_upgrade_receipt",
        "upgrade_receipt",
        "install_receipt",
        "native_install",
        "native_install_receipt",
        "local_build",
        "local_upgrade",
        "local_install",
        "local_main_sync",
        "unified_manifest",
        "release_manifest",
    }
)
ALLOWED_TRUSTED_RECEIPT_SOURCES: frozenset[str] = frozenset(
    {
        "local_build",
        "local_upgrade",
        "local_install",
        "local_main_sync",
        "native_installer",
        "sync_founder_horcrux_local",
        "fractalpus_upgrade",
        "ci_build",
        "release_build",
        "blood_build",
        "native_cutover.installer",
        "native_cutover.manifest",
        "upgrade_cells.local_main_sync",
    }
)
_TRUSTED_RECEIPT_TIMESTAMP_KEYS: tuple[str, ...] = (
    "generated_utc",
    "built_utc",
    "installed_utc",
    "timestamp",
    "timestamp_utc",
    "upgraded_utc",
    "created_utc",
)
_HEX_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_AUTO_REPAIRABLE_EXACT_REASONS: frozenset[str] = frozenset(
    {
        "sums_manifest_mismatch",
        "sha256_mismatch",
        "sha256sums_absent",
    }
)
_AUTO_REPAIRABLE_PREFIX_REASONS: tuple[str, ...] = (
    "missing_from_sha256sums:",
    "invalid_sha256sums:",
    "missing_from_manifest:",
)

DOMAIN_SUBCOMMAND_MAP: dict[str, str] = {
    "hooks": "hooks",
    "bus_comms": "bus-comms",
    "bus-comms": "bus-comms",
    "status": "status",
    "autopilot": "autopilot",
    "smartscripts": "smartscripts",
    "architect": "architect",
    "memory": "memory",
    "mcp": "mcp",
    "oracle": "oracle",
    "oracle_rsi": "oracle",
    "oracle-rsi": "oracle",
    "board": "board",
    "board_ship": "board",
    "board-ship": "board",
    "octopus_brain": "octopus-brain",
    "octopus-brain": "octopus-brain",
    "quality_gates": "quality-gates",
    "quality-gates": "quality-gates",
    "wire_mesh": "wire-mesh",
    "wire-mesh": "wire-mesh",
    "kernel": "kernel",
}

DEFAULT_MIN_EXPECTED_VECTORS: int = 4

MIN_EXPECTED_VECTORS: dict[str, int] = {
    "hooks": 128,
    "bus_comms": 4,
    "bus-comms": 4,
    "status": 4,
    "autopilot": 3,
}

_ALLOWED_NESTED: dict[str, frozenset[str]] = {
    "bus-comms": frozenset({"status"}),
}

_NON_BINARY_SUFFIXES: tuple[str, ...] = (".json", ".txt", ".md", ".sha256", ".sig")


def is_unified_native_binary(binary_path: Path | str) -> bool:
    name = Path(binary_path).name.lower()
    if name in (
        "fractalpus-native",
        "fractalpus-native.exe",
        "fractalpus-nativew",
        "fractalpus-nativew.exe",
    ):
        return True
    if name.startswith(("fractalpus-native-", "fractalpus-nativew-")):
        if name.endswith(_NON_BINARY_SUFFIXES):
            return False
        if "manifest" in name or "sha256sums" in name:
            return False
        return True
    return False


THIN_GUI_TRAMPOLINE_MAX_BYTES: int = 256 * 1024


def check_gui_trampoline_size(binary_path: Path | str) -> dict[str, Any]:
    """Audit a Win32 GUI trampoline binary for existence, MZ magic, and <= 256 KB size."""
    path = Path(binary_path)
    if not path.exists():
        return {
            "ok": False,
            "path": str(path),
            "exists": False,
            "pe_magic": False,
            "size_bytes": 0,
            "max_bytes": THIN_GUI_TRAMPOLINE_MAX_BYTES,
            "reason": "missing",
        }
    try:
        size_bytes = path.stat().st_size
        with path.open("rb") as fh:
            head = fh.read(2)
    except OSError as exc:
        return {
            "ok": False,
            "path": str(path),
            "exists": True,
            "pe_magic": False,
            "size_bytes": 0,
            "max_bytes": THIN_GUI_TRAMPOLINE_MAX_BYTES,
            "reason": f"read_error:{exc}",
        }
    pe_magic = head == b"MZ"
    if not pe_magic:
        return {
            "ok": False,
            "path": str(path),
            "exists": True,
            "pe_magic": False,
            "size_bytes": size_bytes,
            "max_bytes": THIN_GUI_TRAMPOLINE_MAX_BYTES,
            "reason": "not_pe",
        }
    if size_bytes > THIN_GUI_TRAMPOLINE_MAX_BYTES:
        return {
            "ok": False,
            "path": str(path),
            "exists": True,
            "pe_magic": True,
            "size_bytes": size_bytes,
            "max_bytes": THIN_GUI_TRAMPOLINE_MAX_BYTES,
            "reason": "oversized",
        }
    return {
        "ok": True,
        "path": str(path),
        "exists": True,
        "pe_magic": True,
        "size_bytes": size_bytes,
        "max_bytes": THIN_GUI_TRAMPOLINE_MAX_BYTES,
        "reason": "ok",
    }


def canonical_domain_subcommand(
    domain: str, *, native_root: Path | str | None = None
) -> str:
    if not isinstance(domain, str):
        raise ValueError(f"Unsupported domain {domain!r}: expected non-empty string")
    key = domain.strip().lower()
    if not key:
        raise ValueError(f"Unsupported domain {domain!r}")
    if key in DOMAIN_SUBCOMMAND_MAP:
        return DOMAIN_SUBCOMMAND_MAP[key]
    discovered = resolve_discovered_crate_domains(native_root)
    if key in discovered:
        return discovered[key]
    raise ValueError(f"Unsupported domain {domain!r}")


def build_domain_argv(
    binary_path: Path | str,
    domain: str,
    args: Sequence[str] = (),
) -> list[str]:
    subcmd = canonical_domain_subcommand(domain)
    args_list = [str(a) for a in args]
    if is_unified_native_binary(binary_path):
        if args_list:
            first = args_list[0].strip().lower()
            if (
                first in DOMAIN_SUBCOMMAND_MAP
                and DOMAIN_SUBCOMMAND_MAP[first] != subcmd
                and first not in _ALLOWED_NESTED.get(subcmd, frozenset())
            ):
                raise ValueError(f"cross_domain_argv_rejected:{domain}:{args_list[0]}")
            if first == subcmd or DOMAIN_SUBCOMMAND_MAP.get(first) == subcmd:
                return [str(binary_path), subcmd, *args_list[1:]]
        return [str(binary_path), subcmd, *args_list]
    return [str(binary_path), *args_list]


def _canonical_target_identity(name: str) -> str:
    key = name.strip().lower()
    if key in DOMAIN_SUBCOMMAND_MAP:
        return DOMAIN_SUBCOMMAND_MAP[key]
    return key.replace("_", "-")


_MANIFEST_ORGAN_ID = "fractalpus.native_cutover.manifest"
_MANIFEST_CONSUMER_ID = "native_cutover.installer_and_dispatcher_consumer"
_MANIFEST_ACTIVATION_MECHANISM = (
    "fractalpus/native_cutover/installer.py:NativeBinaryInstaller.install_from_dist"
)
_MANIFEST_SURFACE = "session_start"
_MANIFEST_EVENT = "native_cutover.manifest.verified"


def _emit_manifest_decision_effect(
    *,
    effective: bool,
    before: str,
    after: str,
    receipt_id: str,
    phase: str = "session_start",
    detail: Mapping[str, Any] | None = None,
    crashed: bool = False,
) -> dict[str, Any] | None:
    if not os.environ.get("FRACTALPUS_OPS_DIR"):
        return None
    try:
        from fractalpus.native_cutover.circuit_breaker import _is_ledger_suppressed

        if _is_ledger_suppressed():
            return None
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        merged_detail: dict[str, Any] = {
            "surface": _MANIFEST_SURFACE,
            "event": _MANIFEST_EVENT,
        }
        if detail:
            for key, value in detail.items():
                if key != "target":
                    merged_detail[key] = value
        return record_organ_activation(
            _MANIFEST_ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=bool(effective),
            detail=merged_detail,
            ops_dir=None,
            provenance="live_execution",
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": _MANIFEST_ORGAN_ID,
                "identified_consumer": _MANIFEST_CONSUMER_ID,
                "activation_mechanism": _MANIFEST_ACTIVATION_MECHANISM,
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": _MANIFEST_ORGAN_ID,
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 1 if crashed else 0,
                "behavioral_delta": {
                    "changed": bool(effective),
                    "before": str(before),
                    "after": str(after),
                    "receipt_id": str(receipt_id),
                },
            },
        )
    except Exception:
        return None


def validate_oracle_target_report(
    targets_map: Mapping[str, Any],
    *,
    domain: str,
    actual_sha256: str,
    e_value_threshold: float,
    resolved_target: str | None = None,
) -> tuple[bool, str, bool]:
    def _finish(ok: bool, reason: str, flag: bool) -> tuple[bool, str, bool]:
        status = "ok" if ok else reason
        _emit_manifest_decision_effect(
            effective=ok,
            before=f"oracle_report_unchecked:{domain}",
            after=f"oracle_report:{status}",
            receipt_id=f"oracle_report:{domain}:{status}",
            detail={"domain": domain, "ok": ok, "reason": reason},
        )
        return (ok, reason, flag)

    if not isinstance(targets_map, Mapping):
        return _finish(False, f"oracle_target_missing:{domain}", False)

    candidate_keys: list[str] = []
    for key in (domain, domain.replace("-", "_"), domain.replace("_", "-")):
        if key not in candidate_keys:
            candidate_keys.append(key)
    if resolved_target is not None and not (
        resolved_target == "native" and domain != "native"
    ):
        if resolved_target not in candidate_keys:
            candidate_keys.append(resolved_target)

    raw_report: Any = None
    for key in candidate_keys:
        if key in targets_map and targets_map[key] is not None:
            raw_report = targets_map[key]
            break

    if raw_report is None:
        return _finish(False, f"oracle_target_missing:{domain}", False)

    if hasattr(raw_report, "to_dict") and callable(raw_report.to_dict):
        report = raw_report.to_dict()
    elif isinstance(raw_report, Mapping):
        report = raw_report
    else:
        return _finish(False, f"oracle_report_invalid:{domain}", False)

    if not isinstance(report, Mapping):
        return _finish(False, f"oracle_report_invalid:{domain}", False)

    # Enforce embedded target/domain identity matches the requested domain.
    raw_embedded_target = report.get("target")
    if raw_embedded_target is None:
        raw_embedded_target = report.get("domain")
    if not isinstance(raw_embedded_target, str) or not raw_embedded_target.strip():
        return _finish(False, f"missing_embedded_target_identity:{domain}", False)
    if _canonical_target_identity(raw_embedded_target) != _canonical_target_identity(domain):
        return _finish(
            False,
            f"target_identity_mismatch:{domain}:{raw_embedded_target.strip()}",
            False,
        )

    if report.get("promoted") is not True:
        return _finish(False, f"oracle_not_promoted:{domain}", False)

    raw_e_value = report.get("e_value")
    if (
        isinstance(raw_e_value, bool)
        or not isinstance(raw_e_value, (int, float))
        or not math.isfinite(float(raw_e_value))
    ):
        return _finish(False, f"oracle_invalid_e_value:{domain}", False)
    if float(raw_e_value) < float(e_value_threshold):
        return _finish(False, f"oracle_e_value_below_threshold:{domain}", False)

    raw_parity_rate = report.get("parity_rate")
    if (
        isinstance(raw_parity_rate, bool)
        or not isinstance(raw_parity_rate, (int, float))
        or not math.isfinite(float(raw_parity_rate))
    ):
        return _finish(False, f"oracle_invalid_parity_rate:{domain}", False)
    if float(raw_parity_rate) != 1.0:
        return _finish(False, f"oracle_parity_below_100pct:{domain}", False)

    if "parity_exact_match" in report and report["parity_exact_match"] is not True:
        return _finish(False, f"oracle_parity_not_exact:{domain}", False)

    has_vectors = "vectors_evaluated" in report and report["vectors_evaluated"] is not None
    has_parity_total = "parity_total" in report and report["parity_total"] is not None
    if not has_vectors and not has_parity_total:
        return _finish(False, f"oracle_invalid_vectors:{domain}", False)

    raw_vectors = report.get("vectors_evaluated") if has_vectors else None
    raw_parity_total = report.get("parity_total") if has_parity_total else None
    if has_vectors and (
        isinstance(raw_vectors, bool) or not isinstance(raw_vectors, int) or raw_vectors <= 0
    ):
        return _finish(False, f"oracle_invalid_vectors:{domain}", False)
    if has_parity_total and (
        isinstance(raw_parity_total, bool)
        or not isinstance(raw_parity_total, int)
        or raw_parity_total <= 0
    ):
        return _finish(False, f"oracle_invalid_parity_total:{domain}", False)
    if has_vectors and has_parity_total and raw_vectors != raw_parity_total:
        return _finish(
            False,
            f"oracle_parity_count_mismatch:{domain}:vectors_vs_parity_total",
            False,
        )

    vectors_evaluated = int(raw_vectors if has_vectors else raw_parity_total)
    parity_total = int(raw_parity_total if has_parity_total else raw_vectors)

    if (
        ("partial_coverage" in report and report["partial_coverage"] is not False)
        or report.get("limit") is not None
    ):
        return _finish(False, f"oracle_partial_coverage:{domain}:flagged", False)

    dom_lower = domain.strip().lower()
    min_required = MIN_EXPECTED_VECTORS.get(
        dom_lower,
        MIN_EXPECTED_VECTORS.get(
            dom_lower.replace("-", "_"),
            MIN_EXPECTED_VECTORS.get(
                dom_lower.replace("_", "-"),
                DEFAULT_MIN_EXPECTED_VECTORS,
            ),
        ),
    )
    for exp_key in ("expected_vectors", "total_vectors"):
        expected = report.get(exp_key)
        if expected is not None:
            if isinstance(expected, bool) or not isinstance(expected, int) or expected <= 0:
                return _finish(False, f"oracle_invalid_{exp_key}:{domain}", False)
            min_required = max(min_required, expected)
    if vectors_evaluated < min_required:
        return _finish(
            False,
            f"oracle_partial_coverage:{domain}:{vectors_evaluated}<{min_required}",
            False,
        )

    has_passed_vectors = "passed_vectors" in report and report["passed_vectors"] is not None
    has_parity_passed = "parity_passed" in report and report["parity_passed"] is not None
    if not has_passed_vectors and not has_parity_passed:
        return _finish(False, f"oracle_missing_passed_count:{domain}", False)

    if has_passed_vectors:
        pv = report["passed_vectors"]
        if (
            isinstance(pv, bool)
            or not isinstance(pv, int)
            or pv != vectors_evaluated
            or pv != parity_total
        ):
            return _finish(False, f"oracle_parity_count_mismatch:{domain}:passed_vectors", False)
    if has_parity_passed:
        pp = report["parity_passed"]
        if (
            isinstance(pp, bool)
            or not isinstance(pp, int)
            or pp != vectors_evaluated
            or pp != parity_total
        ):
            return _finish(False, f"oracle_parity_count_mismatch:{domain}:parity_passed", False)
    if "parity_mismatches" in report and report["parity_mismatches"] is not None:
        pm = report["parity_mismatches"]
        if isinstance(pm, bool) or not isinstance(pm, int) or pm != 0:
            return _finish(False, f"oracle_parity_mismatches:{domain}:{pm}", False)

    raw_bin_sha = report.get("binary_sha256")
    if not isinstance(raw_bin_sha, str) or not raw_bin_sha.strip():
        return _finish(False, f"oracle_missing_binary_sha256:{domain}", True)
    expected_sha = raw_bin_sha.strip().lower()
    actual_norm = (
        actual_sha256.strip().lower() if isinstance(actual_sha256, str) else ""
    )
    if not actual_norm or not hmac.compare_digest(expected_sha, actual_norm):
        return _finish(False, f"oracle_binary_sha256_mismatch:{domain}", True)

    return _finish(True, "ok", False)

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
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})(?:  |[ \t])(\*?)(.+)$")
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


def _parse_sha256sums_text(text: str) -> dict[str, str]:
    if not text or not text.strip():
        raise ValueError("SHA256SUMS content is empty")

    parsed: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.rstrip("\r")
        if not line.strip():
            continue
        match = _SHA256_LINE_RE.match(line)
        if not match:
            raise ValueError(f"Malformed SHA256SUMS line {lineno}: {line!r}")
        digest = match.group(1).lower()
        filename = _validate_safe_filename(match.group(3))
        if filename in parsed:
            if not hmac.compare_digest(parsed[filename], digest):
                raise ValueError(
                    f"Conflicting duplicate SHA256SUMS entry for {filename!r} on line {lineno}"
                )
            continue
        parsed[filename] = digest

    if not parsed:
        raise ValueError("SHA256SUMS contains no valid entries")
    return parsed


def parse_sha256sums(source: Path | str) -> dict[str, str]:
    if isinstance(source, Path):
        return _parse_sha256sums_text(source.read_text(encoding="utf-8"))

    if not isinstance(source, str):
        raise ValueError(f"Unsupported SHA256SUMS source type: {type(source).__name__}")

    if "\n" in source or "\r" in source:
        return _parse_sha256sums_text(source)

    # Check if it looks like a single checksum line directly
    if _SHA256_LINE_RE.match(source.strip()):
        return _parse_sha256sums_text(source)

    candidate = Path(source)
    if candidate.is_file():
        return _parse_sha256sums_text(candidate.read_text(encoding="utf-8"))

    raise ValueError(f"Invalid SHA256SUMS source (not a file or valid checksum content): {source!r}")


def _resolve_manifest_entry(
    manifest: NativeReleaseManifest,
    *,
    asset_name: str | None = None,
    binary_name: str | None = None,
    target: str | None = None,
    platform_name: str | None = None,
) -> PlatformBinaryEntry | None:
    if target is not None and platform_name is not None:
        return manifest.entry_for(target, platform_name)
    for key in (asset_name, binary_name):
        if not key:
            continue
        for entry in manifest.entries:
            if entry.asset_name == key or entry.installed_name == key:
                return entry
    return None


def _is_auto_repairable_reason(reason: str) -> bool:
    if reason in _AUTO_REPAIRABLE_EXACT_REASONS:
        return True
    return any(reason.startswith(prefix) for prefix in _AUTO_REPAIRABLE_PREFIX_REASONS)


def validate_trusted_local_receipt(
    receipt_path: Path | str,
    *,
    binary_path: Path | str,
    actual_sha256: str | None = None,
    target: str | None = None,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Validate an authentic trusted local build/upgrade/install/manifest receipt.

    Fails closed on symlinks, unreadable/malformed JSON, missing provenance,
    unlisted kind/source, size mismatch, name/target/platform mismatch, or
    SHA-256 mismatch against the live binary.
    """
    rpath = Path(receipt_path)
    bpath = Path(binary_path)

    def _reject(reason: str) -> dict[str, Any]:
        return {"trusted": False, "receipt_path": str(rpath), "reason": reason}

    if rpath.is_symlink():
        return _reject("receipt_is_symlink")
    if not rpath.is_file():
        return _reject("receipt_not_file")

    if not bpath.is_file():
        return _reject("binary_absent")

    try:
        binary_size = bpath.stat().st_size
    except OSError as exc:
        return _reject(f"binary_stat_error: {exc}")

    if actual_sha256 is None:
        try:
            norm_actual = sha256_file(bpath)
        except OSError as exc:
            return _reject(f"binary_read_error: {exc}")
    else:
        try:
            norm_actual = _validate_sha256_hex(actual_sha256, context="actual_sha256")
        except ValueError as exc:
            return _reject(f"invalid_actual_sha256: {exc}")

    try:
        raw_text = rpath.read_text(encoding="utf-8")
    except OSError as exc:
        return _reject(f"receipt_unreadable: {exc}")

    if not raw_text or not raw_text.strip():
        return _reject("receipt_empty")

    try:
        data = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError) as exc:
        return _reject(f"receipt_invalid_json: {exc}")

    if not isinstance(data, dict):
        return _reject("receipt_not_object")

    if isinstance(data.get("entries"), list):
        try:
            manifest = NativeReleaseManifest.from_dict(data)
        except (KeyError, TypeError, ValueError) as exc:
            return _reject(f"invalid_manifest_receipt: {exc}")

        if not manifest.schema_version or not manifest.schema_version.strip():
            return _reject("missing_schema_version")
        if not manifest.generated_utc or not manifest.generated_utc.strip():
            return _reject("missing_generated_utc")
        has_gen = bool(manifest.generation_id and manifest.generation_id.strip())
        has_commit = bool(
            manifest.commit_sha and _HEX_COMMIT_RE.match(manifest.commit_sha.strip())
        )
        if not has_gen and not has_commit:
            return _reject("missing_provenance_id_or_commit")

        matched_entry: PlatformBinaryEntry | None = None
        matched_raw: Mapping[str, Any] | None = None
        raw_entries = data["entries"]
        for idx, entry in enumerate(manifest.entries):
            raw_item = raw_entries[idx] if idx < len(raw_entries) else None
            if target is not None and platform_name is not None:
                if entry.target == target and entry.platform == platform_name:
                    matched_entry = entry
                    matched_raw = raw_item if isinstance(raw_item, Mapping) else None
                    break
            elif entry.installed_name == bpath.name or entry.asset_name == bpath.name:
                matched_entry = entry
                matched_raw = raw_item if isinstance(raw_item, Mapping) else None
                break

        if matched_entry is None:
            return _reject("manifest_entry_not_found")
        if target is not None and matched_entry.target != target:
            return _reject(f"target_mismatch:{matched_entry.target}!={target}")
        if platform_name is not None and matched_entry.platform != platform_name:
            return _reject(
                f"platform_mismatch:{matched_entry.platform}!={platform_name}"
            )
        if not hmac.compare_digest(matched_entry.sha256, norm_actual):
            return _reject("sha256_mismatch")

        if matched_raw is not None and "size_bytes" in matched_raw:
            raw_size = matched_raw["size_bytes"]
            if isinstance(raw_size, bool) or not isinstance(raw_size, int):
                return _reject("invalid_size_bytes")
            if raw_size != binary_size:
                return _reject(f"size_bytes_mismatch:{raw_size}!={binary_size}")
        elif matched_entry.size_bytes > 0 and matched_entry.size_bytes != binary_size:
            return _reject(
                f"size_bytes_mismatch:{matched_entry.size_bytes}!={binary_size}"
            )

        return {
            "trusted": True,
            "receipt_path": str(rpath),
            "sha256": norm_actual,
            "kind": str(data.get("kind") or "unified_manifest"),
            "source": str(data.get("source") or ""),
            "generation_id": manifest.generation_id.strip(),
            "commit_sha": manifest.commit_sha.strip(),
            "reason": "ok",
        }

    # Flat receipt JSON validation
    schema_version = data.get("schema_version")
    if not isinstance(schema_version, str) or not schema_version.strip():
        return _reject("missing_schema_version")

    raw_kind = data.get("kind")
    raw_receipt_type = data.get("receipt_type")
    raw_source = data.get("source")
    any_allowlisted = False

    if raw_kind is not None:
        if not isinstance(raw_kind, str) or raw_kind.strip() not in ALLOWED_TRUSTED_RECEIPT_KINDS:
            return _reject(f"unlisted_kind:{raw_kind!r}")
        any_allowlisted = True
    if raw_receipt_type is not None:
        if (
            not isinstance(raw_receipt_type, str)
            or raw_receipt_type.strip() not in ALLOWED_TRUSTED_RECEIPT_KINDS
        ):
            return _reject(f"unlisted_receipt_type:{raw_receipt_type!r}")
        any_allowlisted = True
    if raw_source is not None:
        if (
            not isinstance(raw_source, str)
            or raw_source.strip() not in ALLOWED_TRUSTED_RECEIPT_SOURCES
        ):
            return _reject(f"unlisted_source:{raw_source!r}")
        any_allowlisted = True

    if not any_allowlisted:
        return _reject("missing_allowlisted_kind_or_source")

    has_timestamp = any(
        isinstance(data.get(k), str) and data[k].strip()
        for k in _TRUSTED_RECEIPT_TIMESTAMP_KEYS
    )
    gen_id_raw = data.get("generation_id")
    has_gen_id = isinstance(gen_id_raw, str) and bool(gen_id_raw.strip())
    commit_raw = data.get("commit_sha")
    has_commit_sha = isinstance(commit_raw, str) and bool(
        _HEX_COMMIT_RE.match(commit_raw.strip())
    )
    if not (has_timestamp or has_gen_id or has_commit_sha):
        return _reject("missing_provenance_timestamp_or_id")

    raw_sha = data.get("sha256")
    if raw_sha is None:
        raw_sha = data.get("binary_sha256")
    if raw_sha is None:
        return _reject("missing_sha256")
    try:
        receipt_sha = _validate_sha256_hex(str(raw_sha), context="receipt sha256")
    except ValueError as exc:
        return _reject(f"invalid_receipt_sha256: {exc}")
    if not hmac.compare_digest(receipt_sha, norm_actual):
        return _reject("sha256_mismatch")

    for size_key in ("size_bytes", "binary_size_bytes"):
        if size_key in data and data[size_key] is not None:
            raw_size = data[size_key]
            if isinstance(raw_size, bool) or not isinstance(raw_size, int):
                return _reject(f"invalid_{size_key}")
            if raw_size != binary_size:
                return _reject(f"size_bytes_mismatch:{raw_size}!={binary_size}")

    allowed_names: set[str] = {bpath.name}
    if target is not None and platform_name is not None:
        try:
            allowed_names.add(installed_binary_name(target, platform_name))
            allowed_names.add(asset_name_for(target, platform_name))
        except ValueError:
            pass
    for name_key in ("binary_name", "installed_name", "asset_name"):
        if name_key in data and data[name_key] is not None:
            raw_name = data[name_key]
            try:
                safe_name = _validate_safe_filename(str(raw_name))
            except ValueError as exc:
                return _reject(f"unsafe_{name_key}: {exc}")
            if safe_name not in allowed_names:
                return _reject(f"{name_key}_mismatch:{safe_name}")

    for plat_key in ("platform", "platform_name"):
        if plat_key in data and data[plat_key] is not None:
            raw_plat = str(data[plat_key]).strip()
            if platform_name is not None and raw_plat != platform_name:
                return _reject(f"platform_mismatch:{raw_plat}!={platform_name}")
    if "target" in data and data["target"] is not None:
        raw_target = str(data["target"]).strip()
        if target is not None and raw_target != target:
            return _reject(f"target_mismatch:{raw_target}!={target}")

    return {
        "trusted": True,
        "receipt_path": str(rpath),
        "sha256": norm_actual,
        "kind": (
            raw_kind.strip()
            if isinstance(raw_kind, str)
            else (raw_receipt_type.strip() if isinstance(raw_receipt_type, str) else "")
        ),
        "source": raw_source.strip() if isinstance(raw_source, str) else "",
        "generation_id": gen_id_raw.strip() if has_gen_id else "",
        "commit_sha": commit_raw.strip() if has_commit_sha else "",
        "reason": "ok",
    }


def auto_repair_stale_sha256sums(
    binary_path: Path | str,
    *,
    sha256sums_path: Path | str | None = None,
    fallback_sha256sums_path: Path | str | None = None,
    manifest_path: Path | str | None = None,
    trusted_receipt_paths: Sequence[Path | str] | None = None,
    repo_root: Path | str | None = None,
    target: str | None = None,
    platform_name: str | None = None,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Repair stale SHA256SUMS/manifest ONLY when backed by a trusted local receipt.

    Strictly fail-closed: if no receipt passes ``validate_trusted_local_receipt``
    against the live binary SHA-256, no file is modified.
    """
    bpath = Path(binary_path)
    slot_dir = bpath.parent
    if not bpath.is_file():
        return {
            "repaired": False,
            "verified": False,
            "tampered": False,
            "reason": "binary_absent",
            "binary_path": str(bpath),
            "actual_sha256": None,
            "receipt_path": None,
            "rejected_receipts": [],
            "updated_files": [],
        }

    actual_sha256 = sha256_file(bpath)
    candidates: list[Path] = []
    seen: set[str] = set()

    def _add_candidate(p: Path | str | None) -> None:
        if p is None:
            return
        cand = Path(p)
        key = os.path.normcase(os.path.abspath(str(cand)))
        if key not in seen:
            seen.add(key)
            candidates.append(cand)

    if trusted_receipt_paths:
        for rp in trusted_receipt_paths:
            _add_candidate(rp)

    for name in TRUSTED_RECEIPT_FILENAMES:
        _add_candidate(slot_dir / name)

    if repo_root is not None:
        rroot = Path(repo_root)
        for name in TRUSTED_RECEIPT_FILENAMES:
            _add_candidate(rroot / ".ops" / name)
            _add_candidate(rroot / ".ops" / "native" / name)

    if manifest_path is not None:
        _add_candidate(manifest_path)
    else:
        _add_candidate(slot_dir / UNIFIED_MANIFEST_FILENAME)
        _add_candidate(slot_dir / MANIFEST_FILENAME)

    trusted: dict[str, Any] | None = None
    rejected: list[dict[str, str]] = []
    for cand in candidates:
        if not cand.exists() and not cand.is_symlink():
            continue
        check = validate_trusted_local_receipt(
            cand,
            binary_path=bpath,
            actual_sha256=actual_sha256,
            target=target,
            platform_name=platform_name,
        )
        if check.get("trusted"):
            trusted = check
            break
        rejected.append(
            {
                "receipt_path": str(cand),
                "reason": str(check.get("reason", "rejected")),
            }
        )

    if trusted is None:
        _emit_manifest_decision_effect(
            effective=False,
            before="stale_sums_repair_requested",
            after="untrusted_or_tampered_binary",
            receipt_id=f"sha256_repair_denied:{actual_sha256[:12]}",
            detail={
                "binary_name": bpath.name,
                "actual_sha256": actual_sha256,
                "rejected_count": len(rejected),
                "repaired": False,
            },
        )
        return {
            "repaired": False,
            "verified": False,
            "tampered": True,
            "reason": "untrusted_or_tampered_binary",
            "binary_path": str(bpath),
            "actual_sha256": actual_sha256,
            "receipt_path": None,
            "rejected_receipts": rejected,
            "updated_files": [],
        }

    names_to_update: list[str] = [bpath.name]
    if target is not None and platform_name is not None:
        try:
            for nm in (
                installed_binary_name(target, platform_name),
                asset_name_for(target, platform_name),
            ):
                if nm not in names_to_update:
                    names_to_update.append(nm)
        except ValueError:
            pass

    sums_targets: list[Path] = []
    seen_sums: set[str] = set()
    for p in (
        slot_dir / SHA256SUMS_FILENAME,
        slot_dir / MAIN_RELEASE_SHA256SUMS_FILENAME,
        Path(sha256sums_path) if sha256sums_path is not None else None,
        Path(fallback_sha256sums_path) if fallback_sha256sums_path is not None else None,
    ):
        if p is None:
            continue
        key = os.path.normcase(os.path.abspath(str(p)))
        if key not in seen_sums:
            seen_sums.add(key)
            sums_targets.append(p)

    updated_files: list[str] = []
    with slot_manifest_lock(slot_dir, timeout_seconds=timeout_seconds):
        for sums_path in sums_targets:
            merged_pairs: dict[str, str] = {}
            if sums_path.is_file():
                try:
                    existing = parse_sha256sums(sums_path)
                except (OSError, ValueError):
                    existing = {}
                merged_pairs.update(existing)
            for nm in names_to_update:
                merged_pairs[_validate_safe_filename(nm)] = actual_sha256
            write_sha256sums(merged_pairs, sums_path)
            updated_files.append(str(sums_path))

        mpath = (
            Path(manifest_path)
            if manifest_path is not None
            else (slot_dir / UNIFIED_MANIFEST_FILENAME)
        )
        if mpath.is_file():
            try:
                old_manifest = NativeReleaseManifest.load_json(mpath)
                needs_update = False
                new_entries: list[PlatformBinaryEntry] = []
                live_size = bpath.stat().st_size
                live_abi = _detect_abi_format(bpath)
                for entry in old_manifest.entries:
                    matches = (
                        (
                            target is not None
                            and platform_name is not None
                            and entry.target == target
                            and entry.platform == platform_name
                        )
                        or entry.installed_name == bpath.name
                        or entry.asset_name == bpath.name
                    )
                    if matches and not hmac.compare_digest(entry.sha256, actual_sha256):
                        needs_update = True
                        new_entries.append(
                            dataclasses.replace(
                                entry,
                                sha256=actual_sha256,
                                size_bytes=live_size,
                                abi_format=live_abi or entry.abi_format,
                            )
                        )
                    else:
                        new_entries.append(entry)
                if needs_update:
                    updated_manifest = NativeReleaseManifest(
                        schema_version=old_manifest.schema_version,
                        version=old_manifest.version,
                        blood_toolchain_version=old_manifest.blood_toolchain_version,
                        generated_utc=_utc_now_iso(),
                        commit_sha=trusted.get("commit_sha") or old_manifest.commit_sha,
                        entries=tuple(new_entries),
                        generation_id=(
                            trusted.get("generation_id")
                            or old_manifest.generation_id
                            or generate_manifest_generation_id()
                        ),
                    )
                    updated_manifest.write_json(mpath)
                    updated_files.append(str(mpath))
            except (OSError, ValueError):
                pass

    verify_sums = (
        sha256sums_path
        if sha256sums_path is not None
        else (slot_dir / SHA256SUMS_FILENAME)
    )
    verify_fb = (
        fallback_sha256sums_path
        if fallback_sha256sums_path is not None
        else (slot_dir / MAIN_RELEASE_SHA256SUMS_FILENAME)
    )
    verify_manifest = (
        manifest_path
        if manifest_path is not None
        else (
            (slot_dir / UNIFIED_MANIFEST_FILENAME)
            if (slot_dir / UNIFIED_MANIFEST_FILENAME).is_file()
            else None
        )
    )
    vr = verify_binary_sha256(
        bpath,
        sha256sums_path=verify_sums,
        fallback_sha256sums_path=verify_fb,
        manifest_path=verify_manifest,
        target=target,
        platform_name=platform_name,
        auto_repair_stale_sums=False,
    )
    repaired = bool(updated_files) and vr.verified
    _emit_manifest_decision_effect(
        effective=repaired,
        before="stale_sums_detected",
        after=f"repaired:{repaired}:verified:{vr.verified}",
        receipt_id=f"sha256_repair:{actual_sha256[:12]}",
        detail={
            "binary_name": bpath.name,
            "actual_sha256": actual_sha256,
            "receipt_path": trusted["receipt_path"],
            "updated_files": list(updated_files),
            "verified": vr.verified,
        },
    )
    return {
        "repaired": repaired,
        "verified": vr.verified,
        "tampered": vr.tampered,
        "reason": "ok" if vr.verified else vr.reason,
        "binary_path": str(bpath),
        "actual_sha256": actual_sha256,
        "receipt_path": trusted["receipt_path"],
        "rejected_receipts": rejected,
        "updated_files": updated_files,
        "verification": vr.to_dict(),
    }


def verify_binary_sha256(
    binary_path: Path | str,
    expected_sha256: str | None = None,
    *,
    sha256sums_path: Path | str | None = None,
    fallback_sha256sums_path: Path | str | None = None,
    manifest_path: Path | str | None = None,
    asset_name: str | None = None,
    target: str | None = None,
    platform_name: str | None = None,
    auto_repair_stale_sums: bool = False,
    trusted_receipt_paths: Sequence[Path | str] | None = None,
    repo_root: Path | str | None = None,
) -> BinaryVerificationResult:
    def _finish(res: BinaryVerificationResult) -> BinaryVerificationResult:
        if (
            auto_repair_stale_sums
            and not res.verified
            and _is_auto_repairable_reason(res.reason)
        ):
            repair = auto_repair_stale_sha256sums(
                binary_path,
                sha256sums_path=sha256sums_path,
                fallback_sha256sums_path=fallback_sha256sums_path,
                manifest_path=manifest_path,
                trusted_receipt_paths=trusted_receipt_paths,
                repo_root=repo_root,
                target=res.target or target,
                platform_name=res.platform or platform_name,
            )
            if repair.get("repaired") and repair.get("verified"):
                vr_dict = repair.get("verification")
                if isinstance(vr_dict, Mapping):
                    return BinaryVerificationResult(
                        verified=bool(vr_dict.get("verified")),
                        tampered=bool(vr_dict.get("tampered")),
                        target=vr_dict.get("target"),
                        platform=vr_dict.get("platform"),
                        asset_name=vr_dict.get("asset_name"),
                        binary_path=vr_dict.get("binary_path"),
                        expected_sha256=vr_dict.get("expected_sha256"),
                        actual_sha256=vr_dict.get("actual_sha256"),
                        reason=str(vr_dict.get("reason", "ok")),
                    )
        if res.verified:
            actual_prefix = (res.actual_sha256 or "")[:12]
            _emit_manifest_decision_effect(
                effective=True,
                before="binary_unverified",
                after=f"verified:{res.asset_name}",
                receipt_id=f"sha256:{actual_prefix}",
                detail={
                    "subject": res.target or "",
                    "asset_name": res.asset_name or "",
                    "verified": True,
                    "tampered": False,
                    "reason": res.reason,
                },
            )
        elif res.tampered:
            _emit_manifest_decision_effect(
                effective=False,
                before="binary_unverified",
                after=f"tampered:{res.reason}",
                receipt_id=f"sha256_tamper:{res.asset_name}",
                detail={
                    "subject": res.target or "",
                    "asset_name": res.asset_name or "",
                    "verified": False,
                    "tampered": True,
                    "reason": res.reason,
                },
            )
        return res

    path = Path(binary_path)
    lookup_name = asset_name if asset_name is not None else path.name

    # Validate explicit asset_name early if given
    if asset_name is not None:
        try:
            lookup_name = _validate_safe_filename(asset_name)
        except ValueError as exc:
            return _finish(
                BinaryVerificationResult(
                    verified=False,
                    tampered=True,
                    target=target,
                    platform=platform_name,
                    asset_name=asset_name,
                    binary_path=str(path),
                    expected_sha256=expected_sha256,
                    actual_sha256=None,
                    reason=f"unsafe_filename: {exc}",
                )
            )

    if not path.is_file():
        return BinaryVerificationResult(
            verified=False,
            tampered=False,
            target=target,
            platform=platform_name,
            asset_name=lookup_name,
            binary_path=str(path),
            expected_sha256=expected_sha256,
            actual_sha256=None,
            reason="binary_absent",
        )

    sums_expected: str | None = None
    manifest_expected: str | None = None
    resolved_target = target
    resolved_platform = platform_name
    resolved_asset = lookup_name

    if sha256sums_path is not None or fallback_sha256sums_path is not None:
        candidate_keys: list[str] = []
        if asset_name is not None:
            candidate_keys.append(lookup_name)
        if path.name not in candidate_keys:
            candidate_keys.append(path.name)
        if resolved_target is not None and resolved_platform is not None:
            try:
                derived_asset = asset_name_for(resolved_target, resolved_platform)
                derived_inst = installed_binary_name(resolved_target, resolved_platform)
                for k in (derived_asset, derived_inst):
                    if k not in candidate_keys:
                        candidate_keys.append(k)
            except ValueError:
                pass

        primary_path = Path(sha256sums_path) if sha256sums_path is not None else None
        fb_path = Path(fallback_sha256sums_path) if fallback_sha256sums_path is not None else None
        checked_any = False

        if primary_path is not None and primary_path.is_file():
            checked_any = True
            try:
                sums = parse_sha256sums(primary_path)
            except Exception as exc:
                return _finish(
                    BinaryVerificationResult(
                        verified=False,
                        tampered=True,
                        target=resolved_target,
                        platform=resolved_platform,
                        asset_name=resolved_asset,
                        binary_path=str(path),
                        expected_sha256=None,
                        actual_sha256=None,
                        reason=f"invalid_sha256sums: {exc}",
                    )
                )
            for key in candidate_keys:
                if key in sums:
                    sums_expected = sums[key]
                    resolved_asset = key
                    break

        if sums_expected is None and fb_path is not None and fb_path.is_file():
            checked_any = True
            try:
                fb_sums = parse_sha256sums(fb_path)
            except Exception as exc:
                return _finish(
                    BinaryVerificationResult(
                        verified=False,
                        tampered=True,
                        target=resolved_target,
                        platform=resolved_platform,
                        asset_name=resolved_asset,
                        binary_path=str(path),
                        expected_sha256=None,
                        actual_sha256=None,
                        reason=f"invalid_sha256sums: {exc}",
                    )
                )
            for key in candidate_keys:
                if key in fb_sums:
                    sums_expected = fb_sums[key]
                    resolved_asset = key
                    break

        if not checked_any and primary_path is not None:
            try:
                parse_sha256sums(primary_path)
            except Exception as exc:
                return _finish(
                    BinaryVerificationResult(
                        verified=False,
                        tampered=True,
                        target=resolved_target,
                        platform=resolved_platform,
                        asset_name=resolved_asset,
                        binary_path=str(path),
                        expected_sha256=None,
                        actual_sha256=None,
                        reason=f"invalid_sha256sums: {exc}",
                    )
                )

        if checked_any and sums_expected is None:
            return _finish(
                BinaryVerificationResult(
                    verified=False,
                    tampered=True,
                    target=resolved_target,
                    platform=resolved_platform,
                    asset_name=resolved_asset,
                    binary_path=str(path),
                    expected_sha256=None,
                    actual_sha256=None,
                    reason=f"missing_from_sha256sums: {lookup_name}",
                )
            )

    if manifest_path is not None:
        try:
            manifest = NativeReleaseManifest.load_json(Path(manifest_path))
        except Exception as exc:
            return _finish(
                BinaryVerificationResult(
                    verified=False,
                    tampered=True,
                    target=resolved_target,
                    platform=resolved_platform,
                    asset_name=resolved_asset,
                    binary_path=str(path),
                    expected_sha256=sums_expected,
                    actual_sha256=None,
                    reason=f"invalid_manifest: {exc}",
                )
            )
        entry = _resolve_manifest_entry(
            manifest,
            asset_name=asset_name,
            binary_name=path.name,
            target=resolved_target,
            platform_name=resolved_platform,
        )
        if entry is None:
            return _finish(
                BinaryVerificationResult(
                    verified=False,
                    tampered=True,
                    target=resolved_target,
                    platform=resolved_platform,
                    asset_name=resolved_asset,
                    binary_path=str(path),
                    expected_sha256=sums_expected,
                    actual_sha256=None,
                    reason=f"missing_from_manifest: {lookup_name}",
                )
            )
        manifest_expected = entry.sha256
        resolved_target = resolved_target or entry.target
        resolved_platform = resolved_platform or entry.platform
        if asset_name is None:
            resolved_asset = entry.asset_name

    if sums_expected is not None and manifest_expected is not None:
        if not hmac.compare_digest(sums_expected, manifest_expected):
            return _finish(
                BinaryVerificationResult(
                    verified=False,
                    tampered=True,
                    target=resolved_target,
                    platform=resolved_platform,
                    asset_name=resolved_asset,
                    binary_path=str(path),
                    expected_sha256=manifest_expected,
                    actual_sha256=None,
                    reason="sums_manifest_mismatch",
                )
            )

    explicit_expected: str | None = None
    if expected_sha256 is not None:
        try:
            explicit_expected = _validate_sha256_hex(expected_sha256, context="expected_sha256")
        except ValueError as exc:
            return _finish(
                BinaryVerificationResult(
                    verified=False,
                    tampered=True,
                    target=resolved_target,
                    platform=resolved_platform,
                    asset_name=resolved_asset,
                    binary_path=str(path),
                    expected_sha256=expected_sha256,
                    actual_sha256=None,
                    reason=f"invalid_expected_sha256: {exc}",
                )
            )

    final_expected = explicit_expected or sums_expected or manifest_expected
    if final_expected is None:
        return _finish(
            BinaryVerificationResult(
                verified=False,
                tampered=True,
                target=resolved_target,
                platform=resolved_platform,
                asset_name=resolved_asset,
                binary_path=str(path),
                expected_sha256=None,
                actual_sha256=None,
                reason="no_expected_sha256",
            )
        )

    if explicit_expected is not None:
        for source_name, other in (
            ("sha256sums", sums_expected),
            ("manifest", manifest_expected),
        ):
            if other is not None and not hmac.compare_digest(explicit_expected, other):
                return _finish(
                    BinaryVerificationResult(
                        verified=False,
                        tampered=True,
                        target=resolved_target,
                        platform=resolved_platform,
                        asset_name=resolved_asset,
                        binary_path=str(path),
                        expected_sha256=explicit_expected,
                        actual_sha256=None,
                        reason=f"expected_{source_name}_mismatch",
                    )
                )

    actual = sha256_file(path)
    if not hmac.compare_digest(actual, final_expected):
        return _finish(
            BinaryVerificationResult(
                verified=False,
                tampered=True,
                target=resolved_target,
                platform=resolved_platform,
                asset_name=resolved_asset,
                binary_path=str(path),
                expected_sha256=final_expected,
                actual_sha256=actual,
                reason="sha256_mismatch",
            )
        )

    return _finish(
        BinaryVerificationResult(
            verified=True,
            tampered=False,
            target=resolved_target,
            platform=resolved_platform,
            asset_name=resolved_asset,
            binary_path=str(path),
            expected_sha256=final_expected,
            actual_sha256=actual,
            reason="ok",
        )
    )


def verify_manifest_directory(
    dist_dir: Path | str,
    *,
    sums_filename: str = SHA256SUMS_FILENAME,
    manifest_filename: str = MANIFEST_FILENAME,
    require_manifest: bool = True,
) -> dict[str, BinaryVerificationResult]:
    root = Path(dist_dir)
    sums_path = root / sums_filename
    manifest_path = root / manifest_filename
    results: dict[str, BinaryVerificationResult] = {}

    def _finish(res: dict[str, BinaryVerificationResult]) -> dict[str, BinaryVerificationResult]:
        all_verified = bool(res) and all(item.verified for item in res.values())
        _emit_manifest_decision_effect(
            effective=all_verified,
            before="manifest_dir_unverified",
            after=f"verified:{all_verified}:entries={len(res)}",
            receipt_id=f"manifest_dir:{len(res)}:{all_verified}",
            detail={
                "entry_count": len(res),
                "all_verified": all_verified,
                "dist_dir": root.name,
            },
        )
        return res

    if not sums_path.is_file():
        results[sums_filename] = BinaryVerificationResult(
            verified=False,
            tampered=True,
            target=None,
            platform=None,
            asset_name=sums_filename,
            binary_path=str(sums_path),
            expected_sha256=None,
            actual_sha256=None,
            reason="sha256sums_absent",
        )
        return _finish(results)

    try:
        sums = parse_sha256sums(sums_path)
    except Exception as exc:
        results[sums_filename] = BinaryVerificationResult(
            verified=False,
            tampered=True,
            target=None,
            platform=None,
            asset_name=sums_filename,
            binary_path=str(sums_path),
            expected_sha256=None,
            actual_sha256=None,
            reason=f"invalid_sha256sums: {exc}",
        )
        return _finish(results)

    manifest: NativeReleaseManifest | None = None
    if manifest_path.is_file():
        try:
            manifest = NativeReleaseManifest.load_json(manifest_path)
        except Exception as exc:
            results[manifest_filename] = BinaryVerificationResult(
                verified=False,
                tampered=True,
                target=None,
                platform=None,
                asset_name=manifest_filename,
                binary_path=str(manifest_path),
                expected_sha256=None,
                actual_sha256=None,
                reason=f"invalid_manifest: {exc}",
            )
            return _finish(results)
    elif require_manifest:
        results[manifest_filename] = BinaryVerificationResult(
            verified=False,
            tampered=True,
            target=None,
            platform=None,
            asset_name=manifest_filename,
            binary_path=str(manifest_path),
            expected_sha256=None,
            actual_sha256=None,
            reason="manifest_absent",
        )
        return _finish(results)

    manifest_by_name: dict[str, PlatformBinaryEntry] = {}
    if manifest is not None:
        for entry in manifest.entries:
            manifest_by_name[entry.asset_name] = entry
            if entry.asset_name not in sums and entry.installed_name not in sums:
                results[entry.asset_name] = BinaryVerificationResult(
                    verified=False,
                    tampered=True,
                    target=entry.target,
                    platform=entry.platform,
                    asset_name=entry.asset_name,
                    binary_path=str(root / entry.asset_name),
                    expected_sha256=entry.sha256,
                    actual_sha256=None,
                    reason="manifest_entry_missing_from_sums",
                )
            else:
                checked_keys: list[str] = []
                for key in (entry.asset_name, entry.installed_name):
                    if key in sums and key not in checked_keys:
                        checked_keys.append(key)
                for key in checked_keys:
                    if not hmac.compare_digest(sums[key], entry.sha256):
                        results[key] = BinaryVerificationResult(
                            verified=False,
                            tampered=True,
                            target=entry.target,
                            platform=entry.platform,
                            asset_name=key,
                            binary_path=str(root / key),
                            expected_sha256=entry.sha256,
                            actual_sha256=None,
                            reason="sums_manifest_mismatch",
                        )

    for filename in sorted(sums):
        if filename in results:
            continue
        entry = manifest_by_name.get(filename)
        if entry is None and manifest is not None:
            for candidate in manifest.entries:
                if candidate.installed_name == filename:
                    entry = candidate
                    break
        target = entry.target if entry is not None else None
        plat = entry.platform if entry is not None else None
        candidate_path = root / filename
        if not candidate_path.is_file() and entry is not None:
            paired_name = (
                entry.installed_name
                if filename == entry.asset_name
                else (entry.asset_name if filename == entry.installed_name else None)
            )
            if paired_name is not None:
                paired_path = root / paired_name
                if paired_path.is_file():
                    candidate_path = paired_path
        results[filename] = verify_binary_sha256(
            candidate_path,
            expected_sha256=sums[filename],
            sha256sums_path=sums_path,
            manifest_path=manifest_path if manifest is not None else None,
            asset_name=filename,
            target=target,
            platform_name=plat,
        )

    return _finish(results)


def check_host_abi_preflight(
    binary_path: Path | str | None = None,
    *,
    platform_name: str | None = None,
    system_root: Path | str | None = None,
) -> AbiPreflightResult:
    plat = (
        resolve_host_platform()
        if platform_name is None
        else _validate_platform(platform_name)
    )
    details: dict[str, Any] = {}
    vcruntime_present: bool | None = None
    executable_bit_ok: bool | None = None
    binary_format: str | None = None
    binary_magic_ok: bool | None = None
    reasons: list[str] = []

    if plat == "windows-x86_64":
        win_root = Path(
            os.environ.get("SystemRoot", r"C:\Windows")
            if system_root is None
            else system_root
        )
        vcruntime_path = win_root / "System32" / "VCRUNTIME140.dll"
        vcruntime_present = vcruntime_path.is_file()
        details["vcruntime_path"] = str(vcruntime_path)
        if not vcruntime_present:
            reasons.append("vcruntime140_missing")

    if binary_path is not None:
        bpath = Path(binary_path)
        details["binary_path"] = str(bpath)
        if not bpath.is_file():
            binary_magic_ok = False
            binary_format = "missing"
            reasons.append("binary_absent")
        else:
            try:
                with bpath.open("rb") as fh:
                    head = fh.read(4)
            except OSError as exc:
                binary_magic_ok = False
                binary_format = "unreadable"
                reasons.append(f"binary_unreadable: {exc}")
                head = b""

            if plat == "windows-x86_64":
                if len(head) >= 2 and head[:2] == b"MZ":
                    binary_format = "PE"
                    binary_magic_ok = True
                else:
                    binary_format = "unknown"
                    binary_magic_ok = False
                    reasons.append("invalid_pe_magic")
            elif plat == "linux-x86_64":
                if len(head) >= 4 and head[:4] == b"\x7fELF":
                    binary_format = "ELF"
                    binary_magic_ok = True
                else:
                    binary_format = "unknown"
                    binary_magic_ok = False
                    reasons.append("invalid_elf_magic")
                if os.name == "posix":
                    try:
                        mode = bpath.stat().st_mode
                        executable_bit_ok = bool(mode & stat.S_IXUSR) and os.access(
                            bpath, os.X_OK
                        )
                    except OSError:
                        executable_bit_ok = False
                    if not executable_bit_ok:
                        reasons.append("executable_bit_missing")
                else:
                    executable_bit_ok = True
                    details["executable_bit_note"] = "skipped_on_windows_host"
            elif plat == "macos-arm64":
                if len(head) >= 4 and head[:4] in _MACHO_MAGICS:
                    binary_format = "Mach-O"
                    binary_magic_ok = True
                else:
                    binary_format = "unknown"
                    binary_magic_ok = False
                    reasons.append("invalid_macho_magic")
                if os.name == "posix":
                    try:
                        mode = bpath.stat().st_mode
                        executable_bit_ok = bool(mode & stat.S_IXUSR) and os.access(
                            bpath, os.X_OK
                        )
                    except OSError:
                        executable_bit_ok = False
                    if not executable_bit_ok:
                        reasons.append("executable_bit_missing")
                else:
                    executable_bit_ok = True
                    details["executable_bit_note"] = "skipped_on_windows_host"

    ok = len(reasons) == 0
    return AbiPreflightResult(
        ok=ok,
        platform=plat,
        vcruntime_present=vcruntime_present,
        executable_bit_ok=executable_bit_ok,
        binary_format=binary_format,
        binary_magic_ok=binary_magic_ok,
        reason="ok" if ok else ",".join(reasons),
        details=details,
    )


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
