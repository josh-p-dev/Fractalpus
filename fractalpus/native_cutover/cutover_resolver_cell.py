"""Pure-Blood cutover resolution, parity evaluation, and verification cell.

Extracted from ``fractalpus.native_cutover.manifest`` via Strangler-Fig refactoring.
Pure Python 3.10+ stdlib module with zero circular top-level imports.
"""

from __future__ import annotations

import dataclasses
import hmac
import json
import math
import os
import re
import stat
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Cutover resolution & verification constants
# ---------------------------------------------------------------------------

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

THIN_GUI_TRAMPOLINE_MAX_BYTES: int = 256 * 1024

_MANIFEST_ORGAN_ID = "fractalpus.native_cutover.manifest"
_MANIFEST_CONSUMER_ID = "native_cutover.installer_and_dispatcher_consumer"
_MANIFEST_ACTIVATION_MECHANISM = (
    "fractalpus/native_cutover/installer.py:NativeBinaryInstaller.install_from_dist"
)
_MANIFEST_SURFACE = "session_start"
_MANIFEST_EVENT = "native_cutover.manifest.verified"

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
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})(?:  |[ \t])(\*?)(.+)$")
_MACHO_MAGICS: tuple[bytes, ...] = (
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xce",
)


# ---------------------------------------------------------------------------
# Stat-keyed hotpath caches (<1ms warm resolution, auto-invalidating on change)
# ---------------------------------------------------------------------------

_CACHE_LOCK = threading.Lock()
_StatFingerprint = tuple[int, int, int, int]
_SHA256SUMS_CACHE: dict[str, tuple[_StatFingerprint, dict[str, str]]] = {}
_MANIFEST_CACHE: dict[str, tuple[_StatFingerprint, Any]] = {}


def _stat_fingerprint(path: Path) -> _StatFingerprint:
    st = path.stat()
    return (st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_ino)


def _norm_cache_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def clear_resolver_caches() -> None:
    """Clear stat-keyed SHA256SUMS and manifest resolution caches."""
    with _CACHE_LOCK:
        _SHA256SUMS_CACHE.clear()
        _MANIFEST_CACHE.clear()


def get_resolver_cache_stats() -> dict[str, int]:
    """Return current entry counts for resolver hotpath caches."""
    with _CACHE_LOCK:
        return {
            "sha256sums_entries": len(_SHA256SUMS_CACHE),
            "manifest_entries": len(_MANIFEST_CACHE),
        }


def _manifest_mod() -> Any:
    """Lazy facade lookup to prevent circular imports and preserve monkeypatches."""
    from fractalpus.native_cutover import manifest as _manifest

    return _manifest


def _load_manifest_cached(path: Path | str) -> Any:
    """Load and parse a ``NativeReleaseManifest`` with stat-fingerprint caching."""
    mpath = Path(path)
    key = _norm_cache_key(mpath)
    try:
        fp = _stat_fingerprint(mpath)
    except OSError:
        with _CACHE_LOCK:
            _MANIFEST_CACHE.pop(key, None)
        raise

    with _CACHE_LOCK:
        cached = _MANIFEST_CACHE.get(key)
        if cached is not None and cached[0] == fp:
            return cached[1]

    manifest_obj = _manifest_mod().NativeReleaseManifest.load_json(mpath)
    with _CACHE_LOCK:
        _MANIFEST_CACHE[key] = (fp, manifest_obj)
    return manifest_obj


# ---------------------------------------------------------------------------
# Target/domain resolution and trampoline audit
# ---------------------------------------------------------------------------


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
    discovered = _manifest_mod().resolve_discovered_crate_domains(native_root)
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


# ---------------------------------------------------------------------------
# Decision effect emission & oracle parity evaluation
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# SHA256SUMS parsing, manifest entry lookup, and auto-repair predicates
# ---------------------------------------------------------------------------


def _parse_sha256sums_text(text: str) -> dict[str, str]:
    if not text or not text.strip():
        raise ValueError("SHA256SUMS content is empty")

    validate_safe_filename = _manifest_mod()._validate_safe_filename
    parsed: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.rstrip("\r")
        if not line.strip():
            continue
        match = _SHA256_LINE_RE.match(line)
        if not match:
            raise ValueError(f"Malformed SHA256SUMS line {lineno}: {line!r}")
        digest = match.group(1).lower()
        filename = validate_safe_filename(match.group(3))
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


def _parse_sha256sums_file_cached(path: Path) -> dict[str, str]:
    key = _norm_cache_key(path)
    try:
        fp = _stat_fingerprint(path)
    except OSError:
        with _CACHE_LOCK:
            _SHA256SUMS_CACHE.pop(key, None)
        raise

    with _CACHE_LOCK:
        cached = _SHA256SUMS_CACHE.get(key)
        if cached is not None and cached[0] == fp:
            return dict(cached[1])

    parsed = _parse_sha256sums_text(path.read_text(encoding="utf-8"))
    with _CACHE_LOCK:
        _SHA256SUMS_CACHE[key] = (fp, dict(parsed))
    return parsed


def parse_sha256sums(source: Path | str) -> dict[str, str]:
    if isinstance(source, Path):
        return _parse_sha256sums_file_cached(source)

    if not isinstance(source, str):
        raise ValueError(f"Unsupported SHA256SUMS source type: {type(source).__name__}")

    if "\n" in source or "\r" in source:
        return _parse_sha256sums_text(source)

    # Check if it looks like a single checksum line directly
    if _SHA256_LINE_RE.match(source.strip()):
        return _parse_sha256sums_text(source)

    candidate = Path(source)
    if candidate.is_file():
        return _parse_sha256sums_file_cached(candidate)

    raise ValueError(f"Invalid SHA256SUMS source (not a file or valid checksum content): {source!r}")


def _resolve_manifest_entry(
    manifest: Any,
    *,
    asset_name: str | None = None,
    binary_name: str | None = None,
    target: str | None = None,
    platform_name: str | None = None,
) -> Any | None:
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


# ---------------------------------------------------------------------------
# Trusted receipt validation & fail-closed stale SHA256SUMS auto-repair
# ---------------------------------------------------------------------------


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
    m = _manifest_mod()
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
            norm_actual = m.sha256_file(bpath)
        except OSError as exc:
            return _reject(f"binary_read_error: {exc}")
    else:
        try:
            norm_actual = m._validate_sha256_hex(actual_sha256, context="actual_sha256")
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
            manifest = m.NativeReleaseManifest.from_dict(data)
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

        matched_entry: Any | None = None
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
        receipt_sha = m._validate_sha256_hex(str(raw_sha), context="receipt sha256")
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
            allowed_names.add(m.installed_binary_name(target, platform_name))
            allowed_names.add(m.asset_name_for(target, platform_name))
        except ValueError:
            pass
    for name_key in ("binary_name", "installed_name", "asset_name"):
        if name_key in data and data[name_key] is not None:
            raw_name = data[name_key]
            try:
                safe_name = m._validate_safe_filename(str(raw_name))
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
    m = _manifest_mod()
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

    actual_sha256 = m.sha256_file(bpath)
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

    for name in m.TRUSTED_RECEIPT_FILENAMES:
        _add_candidate(slot_dir / name)

    if repo_root is not None:
        rroot = Path(repo_root)
        for name in m.TRUSTED_RECEIPT_FILENAMES:
            _add_candidate(rroot / ".ops" / name)
            _add_candidate(rroot / ".ops" / "native" / name)

    if manifest_path is not None:
        _add_candidate(manifest_path)
    else:
        _add_candidate(slot_dir / m.UNIFIED_MANIFEST_FILENAME)
        _add_candidate(slot_dir / m.MANIFEST_FILENAME)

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
                m.installed_binary_name(target, platform_name),
                m.asset_name_for(target, platform_name),
            ):
                if nm not in names_to_update:
                    names_to_update.append(nm)
        except ValueError:
            pass

    sums_targets: list[Path] = []
    seen_sums: set[str] = set()
    for p in (
        slot_dir / m.SHA256SUMS_FILENAME,
        slot_dir / m.MAIN_RELEASE_SHA256SUMS_FILENAME,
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
    with m.slot_manifest_lock(slot_dir, timeout_seconds=timeout_seconds):
        for sums_path in sums_targets:
            merged_pairs: dict[str, str] = {}
            if sums_path.is_file():
                try:
                    existing = parse_sha256sums(sums_path)
                except (OSError, ValueError):
                    existing = {}
                merged_pairs.update(existing)
            for nm in names_to_update:
                merged_pairs[m._validate_safe_filename(nm)] = actual_sha256
            m.write_sha256sums(merged_pairs, sums_path)
            updated_files.append(str(sums_path))

        mpath = (
            Path(manifest_path)
            if manifest_path is not None
            else (slot_dir / m.UNIFIED_MANIFEST_FILENAME)
        )
        if mpath.is_file():
            try:
                old_manifest = m.NativeReleaseManifest.load_json(mpath)
                needs_update = False
                new_entries: list[Any] = []
                live_size = bpath.stat().st_size
                live_abi = m._detect_abi_format(bpath)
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
                    updated_manifest = m.NativeReleaseManifest(
                        schema_version=old_manifest.schema_version,
                        version=old_manifest.version,
                        blood_toolchain_version=old_manifest.blood_toolchain_version,
                        generated_utc=m._utc_now_iso(),
                        commit_sha=trusted.get("commit_sha") or old_manifest.commit_sha,
                        entries=tuple(new_entries),
                        generation_id=(
                            trusted.get("generation_id")
                            or old_manifest.generation_id
                            or m.generate_manifest_generation_id()
                        ),
                    )
                    updated_manifest.write_json(mpath)
                    updated_files.append(str(mpath))
            except (OSError, ValueError):
                pass

    verify_sums = (
        sha256sums_path
        if sha256sums_path is not None
        else (slot_dir / m.SHA256SUMS_FILENAME)
    )
    verify_fb = (
        fallback_sha256sums_path
        if fallback_sha256sums_path is not None
        else (slot_dir / m.MAIN_RELEASE_SHA256SUMS_FILENAME)
    )
    verify_manifest = (
        manifest_path
        if manifest_path is not None
        else (
            (slot_dir / m.UNIFIED_MANIFEST_FILENAME)
            if (slot_dir / m.UNIFIED_MANIFEST_FILENAME).is_file()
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


# ---------------------------------------------------------------------------
# Binary SHA-256 verification, manifest directory audit, and ABI preflight
# ---------------------------------------------------------------------------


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
) -> Any:
    m = _manifest_mod()
    result_cls = m.BinaryVerificationResult

    def _finish(res: Any) -> Any:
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
                    return result_cls(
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
            lookup_name = m._validate_safe_filename(asset_name)
        except ValueError as exc:
            return _finish(
                result_cls(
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
        return result_cls(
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
                derived_asset = m.asset_name_for(resolved_target, resolved_platform)
                derived_inst = m.installed_binary_name(resolved_target, resolved_platform)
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
                    result_cls(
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
                    result_cls(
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
                    result_cls(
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
                result_cls(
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
            manifest = _load_manifest_cached(manifest_path)
        except Exception as exc:
            return _finish(
                result_cls(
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
                result_cls(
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
                result_cls(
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
            explicit_expected = m._validate_sha256_hex(expected_sha256, context="expected_sha256")
        except ValueError as exc:
            return _finish(
                result_cls(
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
            result_cls(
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
                    result_cls(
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

    actual = m.sha256_file(path)
    if not hmac.compare_digest(actual, final_expected):
        return _finish(
            result_cls(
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
        result_cls(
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
    sums_filename: str | None = None,
    manifest_filename: str | None = None,
    require_manifest: bool = True,
) -> dict[str, Any]:
    m = _manifest_mod()
    result_cls = m.BinaryVerificationResult
    sums_name = m.SHA256SUMS_FILENAME if sums_filename is None else sums_filename
    man_name = m.MANIFEST_FILENAME if manifest_filename is None else manifest_filename
    root = Path(dist_dir)
    sums_path = root / sums_name
    manifest_path = root / man_name
    results: dict[str, Any] = {}

    def _finish(res: dict[str, Any]) -> dict[str, Any]:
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
        results[sums_name] = result_cls(
            verified=False,
            tampered=True,
            target=None,
            platform=None,
            asset_name=sums_name,
            binary_path=str(sums_path),
            expected_sha256=None,
            actual_sha256=None,
            reason="sha256sums_absent",
        )
        return _finish(results)

    try:
        sums = parse_sha256sums(sums_path)
    except Exception as exc:
        results[sums_name] = result_cls(
            verified=False,
            tampered=True,
            target=None,
            platform=None,
            asset_name=sums_name,
            binary_path=str(sums_path),
            expected_sha256=None,
            actual_sha256=None,
            reason=f"invalid_sha256sums: {exc}",
        )
        return _finish(results)

    manifest: Any | None = None
    if manifest_path.is_file():
        try:
            manifest = _load_manifest_cached(manifest_path)
        except Exception as exc:
            results[man_name] = result_cls(
                verified=False,
                tampered=True,
                target=None,
                platform=None,
                asset_name=man_name,
                binary_path=str(manifest_path),
                expected_sha256=None,
                actual_sha256=None,
                reason=f"invalid_manifest: {exc}",
            )
            return _finish(results)
    elif require_manifest:
        results[man_name] = result_cls(
            verified=False,
            tampered=True,
            target=None,
            platform=None,
            asset_name=man_name,
            binary_path=str(manifest_path),
            expected_sha256=None,
            actual_sha256=None,
            reason="manifest_absent",
        )
        return _finish(results)

    manifest_by_name: dict[str, Any] = {}
    if manifest is not None:
        for entry in manifest.entries:
            manifest_by_name[entry.asset_name] = entry
            if entry.asset_name not in sums and entry.installed_name not in sums:
                results[entry.asset_name] = result_cls(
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
                        results[key] = result_cls(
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
) -> Any:
    m = _manifest_mod()
    plat = (
        m.resolve_host_platform()
        if platform_name is None
        else m._validate_platform(platform_name)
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
    return m.AbiPreflightResult(
        ok=ok,
        platform=plat,
        vcruntime_present=vcruntime_present,
        executable_bit_ok=executable_bit_ok,
        binary_format=binary_format,
        binary_magic_ok=binary_magic_ok,
        reason="ok" if ok else ",".join(reasons),
        details=details,
    )


def resolve_verified_ops_native_binary(
    repo_root: Path | str | None = None,
    *,
    binary_path: Path | str | None = None,
) -> dict[str, Any]:
    """Resolve and SHA-256 verify ``.ops/native/fractalpus-native(.exe)``.

    Uses stat-keyed SHA256SUMS caching via :func:`verify_binary_sha256` for
    sub-millisecond warm lookups. Fails closed on missing checksums, SHA-256
    mismatch, or unreadable files without raising.
    """
    exe_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    if binary_path is not None:
        bpath = Path(binary_path)
    elif repo_root is not None:
        bpath = Path(repo_root) / ".ops" / "native" / exe_name
    else:
        bpath = Path.cwd() / ".ops" / "native" / exe_name

    if not bpath.is_file():
        return {
            "verified": False,
            "tampered": False,
            "binary_path": str(bpath),
            "actual_sha256": None,
            "expected_sha256": None,
            "sums_path": None,
            "reason": "binary_absent",
        }

    m = _manifest_mod()
    primary_sums = bpath.parent / m.MAIN_RELEASE_SHA256SUMS_FILENAME
    fallback_sums = bpath.parent / m.SHA256SUMS_FILENAME
    has_primary = primary_sums.is_file()
    has_fallback = fallback_sums.is_file()
    if not has_primary and not has_fallback:
        return {
            "verified": False,
            "tampered": False,
            "binary_path": str(bpath),
            "actual_sha256": None,
            "expected_sha256": None,
            "sums_path": None,
            "reason": "checksum_missing",
        }

    chosen_sums = primary_sums if has_primary else fallback_sums
    try:
        vr = verify_binary_sha256(
            bpath,
            sha256sums_path=primary_sums if has_primary else None,
            fallback_sha256sums_path=fallback_sums if has_fallback else None,
            auto_repair_stale_sums=False,
        )
    except OSError as exc:
        return {
            "verified": False,
            "tampered": True,
            "binary_path": str(bpath),
            "actual_sha256": None,
            "expected_sha256": None,
            "sums_path": str(chosen_sums),
            "reason": f"binary_unreadable:{type(exc).__name__}",
        }
    except Exception as exc:  # noqa: BLE001 - fail closed without crashing fastpath
        return {
            "verified": False,
            "tampered": True,
            "binary_path": str(bpath),
            "actual_sha256": None,
            "expected_sha256": None,
            "sums_path": str(chosen_sums),
            "reason": f"verification_error:{type(exc).__name__}",
        }

    return {
        "verified": bool(vr.verified),
        "tampered": bool(vr.tampered),
        "binary_path": str(bpath),
        "actual_sha256": vr.actual_sha256,
        "expected_sha256": vr.expected_sha256,
        "sums_path": str(chosen_sums),
        "reason": str(vr.reason),
    }
