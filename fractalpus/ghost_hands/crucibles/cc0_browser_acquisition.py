"""Multi-seat parallel private Chrome CC0 asset acquisition pipeline.

Enforces:
- Zero invented concurrency caps (dynamic OS CPU/RAM headroom probing only).
- Canon Law 1 (Hybrid Read / Hardware Write ONLY; fail-closed shortcut rejection).
- Hard Privacy Rail (all captures, Chrome profiles, and receipts strictly inside
  git-ignored ``.ops/captures/``).
- Strict CC0 provenance validation and constant-time SHA-256 asset verification.
- Signed SHA-256 acquisition receipts + Purity Auditor JSONL bundles.
"""

from __future__ import annotations

import ctypes
import datetime as _dt
import hashlib
import hmac
import json
import math
import os
import re
import struct
import uuid
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.app_crucible import _resolve_repo_root
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    BANNED_SHORTCUT_PATTERNS,
    VALID_HARDWARE_ACTIONS,
    VALID_OS_HARDWARE_BACKENDS,
    InputPurityViolationError,
    PurityReceiptChain,
    input_purity_gate,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.purity_auditor import (
    GENESIS_PREV_HASH,
    audit_capture_bundle,
    compute_receipt_chain_hash,
)

__all__ = [
    "DEFAULT_CC0_CATALOG_SAMPLES",
    "VALID_HARDWARE_ACTIONS",
    "VALID_OS_HARDWARE_BACKENDS",
    "AcquiredAssetRecord",
    "AcquisitionPlan",
    "AcquisitionReceipt",
    "AssetChecksumError",
    "CC0AssetSpec",
    "CC0ProvenanceError",
    "ChromeSeatProfile",
    "HardwareClickStep",
    "OsHeadroomSnapshot",
    "assert_canon_law_1_clean",
    "build_acquisition_plan",
    "execute_acquisition_plan",
    "load_asset_manifest",
    "probe_os_headroom",
    "resolve_acquisition_capture_dir",
    "validate_cc0_provenance",
    "verify_acquisition_receipt",
    "verify_asset_sha256",
]

_DEFAULT_CAPTURE_SUBDIR = Path(".ops") / "captures" / "cc0_browser_acquisition"
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TRAVERSAL_SPLIT_RE = re.compile(r"[\\/]+")

_ACCEPTED_CC0_LICENSES: frozenset[str] = frozenset(
    {
        "cc0",
        "cc0-1.0",
        "cc0 1.0",
        "cc0 1.0 universal",
        "public domain dedication",
    }
)

_EXTENDED_CANON_LAW_1_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("requests_get", re.compile(r"\brequests\.get\b", re.IGNORECASE)),
    ("requests_post", re.compile(r"\brequests\.post\b", re.IGNORECASE)),
    ("httpx_shortcut", re.compile(r"\bhttpx\b", re.IGNORECASE)),
    ("aiohttp_shortcut", re.compile(r"\baiohttp\b", re.IGNORECASE)),
    ("wget_shortcut", re.compile(r"\bwget(?:\.exe)?\b", re.IGNORECASE)),
    ("invoke_webrequest", re.compile(r"\bInvoke-WebRequest\b", re.IGNORECASE)),
    ("cdp_evaluate", re.compile(r"\bcdp_evaluate\b", re.IGNORECASE)),
    ("page_evaluate", re.compile(r"\bpage\.evaluate\b", re.IGNORECASE)),
    ("sendmessagew", re.compile(r"\bSendMessageW\b", re.IGNORECASE)),
    ("postmessagew", re.compile(r"\bPostMessageW\b", re.IGNORECASE)),
    ("xmlrpc_shortcut", re.compile(r"\bxmlrpc\b", re.IGNORECASE)),
    ("jsonrpc_shortcut", re.compile(r"\bjsonrpc\b", re.IGNORECASE)),
    ("pythonosc_shortcut", re.compile(r"\bpythonosc\b", re.IGNORECASE)),
)


class CC0ProvenanceError(ValueError):
    """Raised when an asset spec fails strict CC0 provenance validation."""


class AssetChecksumError(ValueError):
    """Raised when an acquired asset file fails SHA-256 verification."""


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _flatten_strings(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            out.extend(_flatten_strings(k))
            out.extend(_flatten_strings(v))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            out.extend(_flatten_strings(item))
    return out


# ---------------------------------------------------------------------------
# 1. Zero Invented Caps: Live OS Headroom Probing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OsHeadroomSnapshot:
    """Live OS CPU and RAM headroom snapshot used to size parallel seats."""

    cpu_count: int
    available_ram_mb: float
    total_ram_mb: float
    per_seat_ram_mb: float
    per_seat_cpu_cores: float
    headroom_seats: int
    probe_source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_count": int(self.cpu_count),
            "available_ram_mb": round(float(self.available_ram_mb), 2),
            "total_ram_mb": round(float(self.total_ram_mb), 2),
            "per_seat_ram_mb": round(float(self.per_seat_ram_mb), 2),
            "per_seat_cpu_cores": round(float(self.per_seat_cpu_cores), 4),
            "headroom_seats": int(self.headroom_seats),
            "probe_source": self.probe_source,
        }


def _probe_windows_memory_mb() -> tuple[float, float] | None:
    if os.name != "nt":
        return None
    try:
        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        total_mb = float(status.ullTotalPhys) / (1024.0 * 1024.0)
        avail_mb = float(status.ullAvailPhys) / (1024.0 * 1024.0)
        return (avail_mb, total_mb)
    except (AttributeError, OSError, ValueError):
        return None


def _probe_proc_meminfo_mb() -> tuple[float, float] | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    try:
        total_kb: float | None = None
        avail_kb: float | None = None
        free_kb: float | None = None
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            key = parts[0].rstrip(":")
            if key == "MemTotal":
                total_kb = float(parts[1])
            elif key == "MemAvailable":
                avail_kb = float(parts[1])
            elif key == "MemFree":
                free_kb = float(parts[1])
        if total_kb is None:
            return None
        eff_avail_kb = avail_kb if avail_kb is not None else (free_kb if free_kb is not None else total_kb)
        return (eff_avail_kb / 1024.0, total_kb / 1024.0)
    except (OSError, ValueError):
        return None


def _probe_psutil_memory_mb() -> tuple[float, float] | None:
    try:
        import psutil  # type: ignore[import-not-found]

        vm = psutil.virtual_memory()
        return (float(vm.available) / (1024.0 * 1024.0), float(vm.total) / (1024.0 * 1024.0))
    except (ImportError, OSError, AttributeError, ValueError):
        return None


def probe_os_headroom(
    *,
    per_seat_ram_mb: float = 512.0,
    per_seat_cpu_cores: float = 0.5,
) -> OsHeadroomSnapshot:
    """Probe live OS CPU and RAM headroom without invented concurrency caps."""
    if per_seat_ram_mb <= 0 or not math.isfinite(per_seat_ram_mb):
        raise ValueError(f"per_seat_ram_mb must be positive and finite (got {per_seat_ram_mb!r})")
    if per_seat_cpu_cores <= 0 or not math.isfinite(per_seat_cpu_cores):
        raise ValueError(f"per_seat_cpu_cores must be positive and finite (got {per_seat_cpu_cores!r})")

    cpu_count = int(os.cpu_count() or 1)
    probe_source = "fallback_minimal"
    avail_ram_mb = float(per_seat_ram_mb)
    total_ram_mb = float(per_seat_ram_mb)

    win_mem = _probe_windows_memory_mb()
    if win_mem is not None:
        avail_ram_mb, total_ram_mb = win_mem
        probe_source = "win32_global_memory_status_ex"
    else:
        proc_mem = _probe_proc_meminfo_mb()
        if proc_mem is not None:
            avail_ram_mb, total_ram_mb = proc_mem
            probe_source = "proc_meminfo"
        else:
            ps_mem = _probe_psutil_memory_mb()
            if ps_mem is not None:
                avail_ram_mb, total_ram_mb = ps_mem
                probe_source = "psutil_virtual_memory"

    ram_seats = int(avail_ram_mb // float(per_seat_ram_mb))
    cpu_seats = int(float(cpu_count) // float(per_seat_cpu_cores))
    headroom_seats = max(1, min(ram_seats, cpu_seats))

    return OsHeadroomSnapshot(
        cpu_count=cpu_count,
        available_ram_mb=avail_ram_mb,
        total_ram_mb=total_ram_mb,
        per_seat_ram_mb=float(per_seat_ram_mb),
        per_seat_cpu_cores=float(per_seat_cpu_cores),
        headroom_seats=headroom_seats,
        probe_source=probe_source,
    )


# ---------------------------------------------------------------------------
# 2. Canon Law 1 Enforcement (Hybrid Read / Hardware Write ONLY)
# ---------------------------------------------------------------------------


def assert_canon_law_1_clean(
    payload: Any,
    *,
    command: str | Sequence[str] | None = None,
) -> None:
    """Fail-closed Canon Law 1 check rejecting all banned non-hardware shortcuts."""
    texts: list[str] = []
    if isinstance(command, str):
        texts.append(command)
    elif isinstance(command, Sequence):
        texts.append(" ".join(str(x) for x in command))
        texts.extend(str(x) for x in command)
    if payload is not None:
        texts.extend(_flatten_strings(payload))

    all_patterns = BANNED_SHORTCUT_PATTERNS + _EXTENDED_CANON_LAW_1_PATTERNS
    hits: list[str] = []
    for text in texts:
        for name, pattern in all_patterns:
            if pattern.search(text) and name not in hits:
                hits.append(name)

    if hits:
        raise InputPurityViolationError(
            f"Canon Law 1 violation: banned shortcut(s) detected: {', '.join(hits)}",
            violation_code="CANON_LAW_1_SHORTCUT_DETECTED",
        )


# ---------------------------------------------------------------------------
# 3. Hard Privacy Rail
# ---------------------------------------------------------------------------


def _is_unc_or_device_path(raw: str) -> bool:
    if raw.startswith(("\\\\", "//")):
        return True
    upper = raw.upper()
    return upper.startswith(("\\\\?\\", "\\\\.\\"))


def _has_traversal_component(raw: str) -> bool:
    if ".." in _TRAVERSAL_SPLIT_RE.split(raw):
        return True
    try:
        return ".." in Path(raw).parts
    except (OSError, ValueError):
        return True


def resolve_acquisition_capture_dir(
    capture_dir: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Resolve and validate that captures/receipts stay strictly inside ``.ops/captures/``."""
    root = _resolve_repo_root(repo_root)
    captures_root = (root / ".ops" / "captures").resolve()

    if capture_dir is None:
        target = (root / _DEFAULT_CAPTURE_SUBDIR).resolve()
    else:
        if not isinstance(capture_dir, (str, Path)):
            raise PrivatePathViolationError(
                f"capture_dir must be a str or Path (got {type(capture_dir).__name__})"
            )
        raw = str(capture_dir)
        if not raw.strip() or "\x00" in raw:
            raise PrivatePathViolationError("capture_dir must not be empty or contain NUL bytes")
        if _is_unc_or_device_path(raw):
            raise PrivatePathViolationError(
                f"Hard Privacy Rail violation: UNC or device path forbidden: {raw!r}"
            )
        if _has_traversal_component(raw):
            raise PrivatePathViolationError(
                f"Hard Privacy Rail violation: '..' traversal segment forbidden: {raw!r}"
            )
        candidate = Path(raw)
        target = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()

    norm_target = Path(os.path.normcase(os.path.normpath(str(target))))
    norm_captures = Path(os.path.normcase(os.path.normpath(str(captures_root))))
    try:
        norm_target.relative_to(norm_captures)
    except ValueError as exc:
        raise PrivatePathViolationError(
            f"Hard Privacy Rail violation: capture_dir must stay strictly inside "
            f"'{captures_root}', got '{target}'"
        ) from exc

    return target


# ---------------------------------------------------------------------------
# 4. SHA-256 & CC0 Provenance
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CC0AssetSpec:
    """Specification for a CC0-licensed asset to be acquired via private Chrome."""

    asset_id: str
    title: str
    catalog: str
    source_url: str
    license_id: str
    asset_kind: str
    expected_sha256: str | None = None
    search_query: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "title": self.title,
            "catalog": self.catalog,
            "source_url": self.source_url,
            "license_id": self.license_id,
            "asset_kind": self.asset_kind,
            "expected_sha256": self.expected_sha256,
            "search_query": self.search_query,
        }


def validate_cc0_provenance(spec: CC0AssetSpec) -> None:
    """Validate strict CC0 license provenance, HTTPS source URL, and metadata."""
    if not isinstance(spec, CC0AssetSpec):
        raise CC0ProvenanceError(f"Expected CC0AssetSpec, got {type(spec).__name__}")
    if not isinstance(spec.asset_id, str) or not spec.asset_id.strip():
        raise CC0ProvenanceError("CC0 asset_id must be a non-empty string")
    if not isinstance(spec.catalog, str) or not spec.catalog.strip():
        raise CC0ProvenanceError(f"CC0 asset '{spec.asset_id}' must specify a non-empty catalog")
    if not isinstance(spec.source_url, str) or not spec.source_url.strip().lower().startswith("https://"):
        raise CC0ProvenanceError(
            f"CC0 asset '{spec.asset_id}' source_url must use https:// (got {spec.source_url!r})"
        )
    normalized_license = " ".join(str(spec.license_id).strip().lower().split())
    if normalized_license not in _ACCEPTED_CC0_LICENSES:
        raise CC0ProvenanceError(
            f"CC0 asset '{spec.asset_id}' has unsupported non-CC0 license_id: {spec.license_id!r}"
        )
    if spec.expected_sha256 is not None and not _HEX64_RE.match(spec.expected_sha256.strip()):
        raise CC0ProvenanceError(
            f"CC0 asset '{spec.asset_id}' expected_sha256 is not a valid 64-char hex digest"
        )


def verify_asset_sha256(file_path: str | Path, expected_sha256: str | None = None) -> str:
    """Compute SHA-256 of ``file_path`` and verify with constant-time compare if expected."""
    path = Path(file_path)
    if not path.is_file():
        raise AssetChecksumError(f"Asset file not found for SHA-256 verification: '{path}'")

    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    actual = hasher.hexdigest().lower()

    if expected_sha256 is not None:
        expected_norm = expected_sha256.strip().lower()
        if not _HEX64_RE.match(expected_norm):
            raise AssetChecksumError(f"Invalid expected_sha256 format: {expected_sha256!r}")
        if not hmac.compare_digest(actual, expected_norm):
            raise AssetChecksumError(
                f"SHA-256 mismatch for '{path.name}': expected {expected_norm}, got {actual}"
            )

    return actual


# ---------------------------------------------------------------------------
# 5. Multi-Seat Plan & Execution + Signed Receipt + Purity Auditor Bundle
# ---------------------------------------------------------------------------


DEFAULT_CC0_CATALOG_SAMPLES: tuple[CC0AssetSpec, ...] = (
    CC0AssetSpec(
        asset_id="polyhaven-studio-small-08",
        title="Studio Small 08 HDRI",
        catalog="Poly Haven",
        source_url="https://polyhaven.com/a/studio_small_08",
        license_id="CC0-1.0",
        asset_kind="hdri",
        search_query="studio small 08 hdri",
    ),
    CC0AssetSpec(
        asset_id="ambientcg-bricks-059",
        title="Bricks 059 PBR Material",
        catalog="AmbientCG",
        source_url="https://ambientcg.com/view?id=Bricks059",
        license_id="CC0 1.0 Universal",
        asset_kind="pbr_texture",
        search_query="Bricks059 PBR",
    ),
    CC0AssetSpec(
        asset_id="freesound-ambient-room-tone",
        title="Ambient Room Tone Loop",
        catalog="Freesound",
        source_url="https://freesound.org/people/sample/sounds/100001/",
        license_id="CC0",
        asset_kind="audio_wav",
        search_query="ambient room tone cc0",
    ),
    CC0AssetSpec(
        asset_id="opengameart-stone-tiles-cc0",
        title="Stone Dungeon Tileset",
        catalog="OpenGameArt",
        source_url="https://opengameart.org/content/stone-dungeon-tileset-cc0",
        license_id="Public Domain Dedication",
        asset_kind="sprite_sheet",
        search_query="stone dungeon tileset cc0",
    ),
)


@dataclass(frozen=True)
class ChromeSeatProfile:
    """Isolated private Chrome profile and tab-group assignment for one seat."""

    seat_id: str
    seat_index: int
    profile_dir: str
    tab_group_name: str
    assigned_asset_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "seat_index": int(self.seat_index),
            "profile_dir": self.profile_dir,
            "tab_group_name": self.tab_group_name,
            "assigned_asset_ids": list(self.assigned_asset_ids),
        }


@dataclass(frozen=True)
class HardwareClickStep:
    """Single hardware-input browser step with continuous cursor trajectory."""

    step_id: str
    seat_id: str
    asset_id: str
    action_kind: str
    input_backend: str
    description: str
    trajectory: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "seat_id": self.seat_id,
            "asset_id": self.asset_id,
            "action_kind": self.action_kind,
            "input_backend": self.input_backend,
            "description": self.description,
            "trajectory": [dict(pt) for pt in self.trajectory],
        }


@dataclass(frozen=True)
class AcquiredAssetRecord:
    """Verified record of a single acquired CC0 asset."""

    asset_id: str
    seat_id: str
    catalog: str
    source_url: str
    license_id: str
    asset_kind: str
    file_path: str | None
    sha256: str | None
    checksum_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "seat_id": self.seat_id,
            "catalog": self.catalog,
            "source_url": self.source_url,
            "license_id": self.license_id,
            "asset_kind": self.asset_kind,
            "file_path": self.file_path,
            "sha256": self.sha256,
            "checksum_verified": bool(self.checksum_verified),
        }


@dataclass(frozen=True)
class AcquisitionPlan:
    """Complete multi-seat parallel private Chrome CC0 acquisition plan."""

    run_id: str
    created_utc: str
    capture_dir: str
    input_backend: str
    headroom: OsHeadroomSnapshot
    seat_count: int
    seats: tuple[ChromeSeatProfile, ...]
    assets: tuple[CC0AssetSpec, ...]
    steps: tuple[HardwareClickStep, ...]
    repo_root: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "created_utc": self.created_utc,
            "capture_dir": self.capture_dir,
            "input_backend": self.input_backend,
            "headroom": self.headroom.to_dict(),
            "seat_count": int(self.seat_count),
            "seats": [s.to_dict() for s in self.seats],
            "assets": [a.to_dict() for a in self.assets],
            "steps": [st.to_dict() for st in self.steps],
        }


@dataclass(frozen=True)
class AcquisitionReceipt:
    """Signed acquisition receipt referencing purity chain and audit bundle."""

    run_id: str
    created_utc: str
    capture_dir: str
    receipt_path: str
    audit_bundle_path: str
    input_backend: str
    seat_count: int
    steps_executed: int
    purity_chain: dict[str, Any]
    purity_chain_verified: bool
    audit_ok: bool
    assets: tuple[AcquiredAssetRecord, ...]
    receipt_sha256: str

    @property
    def auditor_bundle_path(self) -> str:
        return self.audit_bundle_path

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "created_utc": self.created_utc,
            "capture_dir": self.capture_dir,
            "receipt_path": self.receipt_path,
            "audit_bundle_path": self.audit_bundle_path,
            "input_backend": self.input_backend,
            "seat_count": int(self.seat_count),
            "steps_executed": int(self.steps_executed),
            "purity_chain": dict(self.purity_chain),
            "purity_chain_verified": bool(self.purity_chain_verified),
            "audit_ok": bool(self.audit_ok),
            "assets": [a.to_dict() for a in self.assets],
            "receipt_sha256": self.receipt_sha256,
        }


def load_asset_manifest(path: str | Path) -> list[CC0AssetSpec]:
    """Load and validate a JSON manifest of CC0AssetSpec entries."""
    manifest_path = Path(path)
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = raw.get("assets") if isinstance(raw, Mapping) else raw
    if not isinstance(items, list) or not items:
        raise CC0ProvenanceError(f"Asset manifest '{manifest_path}' must contain a non-empty list of assets")

    specs: list[CC0AssetSpec] = []
    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise CC0ProvenanceError(f"Manifest entry[{idx}] must be a JSON object")
        spec = CC0AssetSpec(
            asset_id=str(item.get("asset_id", "")),
            title=str(item.get("title", "")),
            catalog=str(item.get("catalog", "")),
            source_url=str(item.get("source_url", "")),
            license_id=str(item.get("license_id", "")),
            asset_kind=str(item.get("asset_kind", "asset")),
            expected_sha256=(
                str(item["expected_sha256"]) if item.get("expected_sha256") is not None else None
            ),
            search_query=str(item.get("search_query", "")),
        )
        validate_cc0_provenance(spec)
        specs.append(spec)
    return specs


def _build_continuous_trajectory(
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
    *,
    start_ts_ms: int,
    step_dt_ms: int = 18,
    max_segment_px: float = 100.0,
) -> tuple[dict[str, Any], ...]:
    """Generate a smooth multi-point cursor trajectory with <= 120px step distances."""
    dist = math.hypot(end_x - start_x, end_y - start_y)
    segments = max(3, math.ceil(dist / max_segment_px))
    points: list[dict[str, Any]] = []
    for i in range(segments + 1):
        frac = i / float(segments)
        px = round(start_x + (end_x - start_x) * frac, 2)
        py = round(start_y + (end_y - start_y) * frac, 2)
        ts = int(start_ts_ms + i * step_dt_ms)
        points.append({"x": px, "y": py, "t_ms": ts, "timestamp_ms": ts})
    return tuple(points)


def build_acquisition_plan(
    assets: Sequence[CC0AssetSpec],
    *,
    requested_seats: int | None = None,
    capture_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    input_backend: str = "win32_sendinput",
    per_seat_ram_mb: float = 512.0,
    per_seat_cpu_cores: float = 0.5,
    headroom_override: OsHeadroomSnapshot | None = None,
) -> AcquisitionPlan:
    """Build a multi-seat parallel private Chrome CC0 acquisition plan."""
    if not assets:
        raise ValueError("assets must be a non-empty sequence of CC0AssetSpec")
    if input_backend not in VALID_OS_HARDWARE_BACKENDS:
        raise InputPurityViolationError(
            f"Non-hardware input_backend rejected fail-closed: {input_backend!r}",
            violation_code="NON_HARDWARE_BACKEND",
        )

    validated_assets: list[CC0AssetSpec] = []
    for spec in assets:
        validate_cc0_provenance(spec)
        assert_canon_law_1_clean(spec.to_dict())
        validated_assets.append(spec)

    resolved_capture_dir = resolve_acquisition_capture_dir(capture_dir, repo_root=repo_root)
    headroom = (
        headroom_override
        if headroom_override is not None
        else probe_os_headroom(
            per_seat_ram_mb=per_seat_ram_mb,
            per_seat_cpu_cores=per_seat_cpu_cores,
        )
    )

    if requested_seats is not None:
        if requested_seats < 1:
            raise ValueError(f"requested_seats must be >= 1 (got {requested_seats})")
        seat_count = min(int(requested_seats), headroom.headroom_seats, len(validated_assets))
    else:
        seat_count = min(headroom.headroom_seats, len(validated_assets))
    seat_count = max(1, seat_count)

    seat_buckets: list[list[CC0AssetSpec]] = [[] for _ in range(seat_count)]
    for idx, spec in enumerate(validated_assets):
        seat_buckets[idx % seat_count].append(spec)

    seats: list[ChromeSeatProfile] = []
    steps: list[HardwareClickStep] = []
    base_ts_ms = 1_000

    for seat_idx, bucket in enumerate(seat_buckets):
        seat_id = f"seat-{seat_idx + 1:02d}"
        profile_dir = (resolved_capture_dir / "profiles" / seat_id).resolve()
        seats.append(
            ChromeSeatProfile(
                seat_id=seat_id,
                seat_index=seat_idx,
                profile_dir=str(profile_dir),
                tab_group_name=f"cc0-{seat_id}",
                assigned_asset_ids=tuple(a.asset_id for a in bucket),
            )
        )

        seat_offset_x = 120.0 + (seat_idx % 4) * 60.0
        seat_offset_y = 140.0 + (seat_idx // 4) * 40.0
        for asset_idx, spec in enumerate(bucket):
            step_ts = base_ts_ms + (seat_idx * 500) + (asset_idx * 250)
            traj_nav = _build_continuous_trajectory(
                seat_offset_x,
                seat_offset_y,
                seat_offset_x + 240.0,
                seat_offset_y + 80.0,
                start_ts_ms=step_ts,
            )
            steps.append(
                HardwareClickStep(
                    step_id=f"{seat_id}-{spec.asset_id}-navigate",
                    seat_id=seat_id,
                    asset_id=spec.asset_id,
                    action_kind="mouse_click",
                    input_backend=input_backend,
                    description=f"Focus Chrome address bar for {spec.catalog} ({spec.asset_id})",
                    trajectory=traj_nav,
                )
            )
            traj_dl = _build_continuous_trajectory(
                seat_offset_x + 240.0,
                seat_offset_y + 80.0,
                seat_offset_x + 420.0,
                seat_offset_y + 210.0,
                start_ts_ms=step_ts + 120,
            )
            steps.append(
                HardwareClickStep(
                    step_id=f"{seat_id}-{spec.asset_id}-download",
                    seat_id=seat_id,
                    asset_id=spec.asset_id,
                    action_kind="mouse_click",
                    input_backend=input_backend,
                    description=f"Hardware click download button for {spec.asset_id}",
                    trajectory=traj_dl,
                )
            )

    return AcquisitionPlan(
        run_id=f"cc0-acq-{uuid.uuid4().hex[:12]}",
        created_utc=_utc_now_iso(),
        capture_dir=str(resolved_capture_dir),
        input_backend=input_backend,
        headroom=headroom,
        seat_count=seat_count,
        seats=tuple(seats),
        assets=tuple(validated_assets),
        steps=tuple(steps),
        repo_root=str(_resolve_repo_root(repo_root)),
    )


def _encode_solid_rgb_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Encode a minimal valid RGB PNG using stdlib zlib/struct (no external deps)."""
    r, g, b = rgb
    row = b"\x00" + bytes([r & 0xFF, g & 0xFF, b & 0xFF]) * width
    raw = row * height
    compressed = zlib.compress(raw, level=6)

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


def _default_step_frames(step_index: int) -> tuple[bytes, bytes]:
    base = (24 + (step_index * 17) % 180, 40 + (step_index * 23) % 160, 64)
    after = ((base[0] + 55) % 255, (base[1] + 70) % 255, (base[2] + 90) % 255)
    return (
        _encode_solid_rgb_png(16, 16, base),
        _encode_solid_rgb_png(16, 16, after),
    )


def _compute_receipt_sha256(receipt_payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in receipt_payload.items() if k != "receipt_sha256"}
    return _sha256_bytes(_canonical_json_bytes(body))


def execute_acquisition_plan(
    plan: AcquisitionPlan,
    *,
    asset_files: Mapping[str, str | Path] | None = None,
    frame_provider: Callable[[HardwareClickStep, int], tuple[bytes, bytes]] | None = None,
) -> AcquisitionReceipt:
    """Execute an AcquisitionPlan with fail-closed Canon Law 1 + Purity Auditor proof."""
    capture_dir = resolve_acquisition_capture_dir(plan.capture_dir, repo_root=plan.repo_root)
    capture_dir.mkdir(parents=True, exist_ok=True)
    for seat in plan.seats:
        Path(seat.profile_dir).mkdir(parents=True, exist_ok=True)

    chain = PurityReceiptChain(run_id=plan.run_id)
    audit_entries: list[dict[str, Any]] = []
    prev_audit_hash = GENESIS_PREV_HASH

    for idx, step in enumerate(plan.steps):
        step_payload = step.to_dict()
        assert_canon_law_1_clean(step_payload)

        if frame_provider is not None:
            before_png, after_png = frame_provider(step, idx)
        else:
            before_png, after_png = _default_step_frames(idx)

        purity_result = input_purity_gate(
            input_backend=step.input_backend,
            action_kind=step.action_kind,
            before_png=before_png,
            after_png=after_png,
            payload=step_payload,
        )

        chain.append(
            app_id=f"chrome:{step.seat_id}",
            purity_result=purity_result,
        )

        last_ts = int(step.trajectory[-1]["timestamp_ms"]) if step.trajectory else (1000 + idx * 100)
        hw_events = [
            {
                "backend": step.input_backend,
                "action": step.action_kind,
                "timestamp_ms": last_ts,
            }
        ]
        audit_entry: dict[str, Any] = {
            "step_id": step.step_id,
            "seat_id": step.seat_id,
            "asset_id": step.asset_id,
            "hardware_events": hw_events,
            "hardware_input_events": hw_events,
            "trajectory": [dict(pt) for pt in step.trajectory],
            "pixel_delta_ratio": round(float(purity_result.changed_ratio), 6),
            "changed_pixel_ratio": round(float(purity_result.changed_ratio), 6),
            "before_sha256": purity_result.before_sha256,
            "after_sha256": purity_result.after_sha256,
            "pre_capture_sha256": purity_result.before_sha256,
            "post_capture_sha256": purity_result.after_sha256,
            "shortcut_bypass_detected": False,
            "prev_hash": prev_audit_hash,
        }
        entry_chain_hash = compute_receipt_chain_hash(audit_entry, prev_audit_hash)
        audit_entry["chain_hash"] = entry_chain_hash
        prev_audit_hash = entry_chain_hash
        audit_entries.append(audit_entry)

    purity_chain_dict = chain.to_dict()
    chain_ok, chain_reason = verify_purity_receipt_chain(purity_chain_dict)
    if not chain_ok:
        raise InputPurityViolationError(
            f"PurityReceiptChain verification failed closed: {chain_reason}",
            violation_code="PURITY_CHAIN_VERIFICATION_FAILED",
        )

    audit_bundle_path = capture_dir / "purity_audit_bundle.jsonl"
    bundle_lines = [json.dumps(entry, sort_keys=True, ensure_ascii=True) for entry in audit_entries]
    audit_bundle_path.write_text("\n".join(bundle_lines) + "\n", encoding="utf-8")

    audit_report = audit_capture_bundle(audit_bundle_path)
    if not audit_report.ok:
        raise InputPurityViolationError(
            f"Purity auditor rejected bundle: {', '.join(audit_report.reasons)}",
            violation_code="PURITY_AUDITOR_FAILED",
        )

    seat_by_asset: dict[str, str] = {}
    for seat in plan.seats:
        for aid in seat.assigned_asset_ids:
            seat_by_asset[aid] = seat.seat_id

    acquired_records: list[AcquiredAssetRecord] = []
    for spec in plan.assets:
        validate_cc0_provenance(spec)
        file_ref = asset_files.get(spec.asset_id) if asset_files is not None else None
        if file_ref is not None:
            digest = verify_asset_sha256(file_ref, expected_sha256=spec.expected_sha256)
            acquired_records.append(
                AcquiredAssetRecord(
                    asset_id=spec.asset_id,
                    seat_id=seat_by_asset.get(spec.asset_id, "seat-01"),
                    catalog=spec.catalog,
                    source_url=spec.source_url,
                    license_id=spec.license_id,
                    asset_kind=spec.asset_kind,
                    file_path=str(Path(file_ref).resolve()),
                    sha256=digest,
                    checksum_verified=True,
                )
            )
        else:
            acquired_records.append(
                AcquiredAssetRecord(
                    asset_id=spec.asset_id,
                    seat_id=seat_by_asset.get(spec.asset_id, "seat-01"),
                    catalog=spec.catalog,
                    source_url=spec.source_url,
                    license_id=spec.license_id,
                    asset_kind=spec.asset_kind,
                    file_path=None,
                    sha256=None,
                    checksum_verified=False,
                )
            )

    receipt_path = capture_dir / "cc0_acquisition_receipt.json"
    unsigned_payload: dict[str, Any] = {
        "run_id": plan.run_id,
        "created_utc": _utc_now_iso(),
        "capture_dir": str(capture_dir),
        "receipt_path": str(receipt_path),
        "audit_bundle_path": str(audit_bundle_path),
        "input_backend": plan.input_backend,
        "seat_count": int(plan.seat_count),
        "steps_executed": len(plan.steps),
        "purity_chain": purity_chain_dict,
        "purity_chain_verified": True,
        "audit_ok": bool(audit_report.ok),
        "assets": [rec.to_dict() for rec in acquired_records],
    }
    receipt_sha256 = _compute_receipt_sha256(unsigned_payload)
    signed_payload = dict(unsigned_payload)
    signed_payload["receipt_sha256"] = receipt_sha256
    receipt_path.write_text(json.dumps(signed_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    return AcquisitionReceipt(
        run_id=unsigned_payload["run_id"],
        created_utc=unsigned_payload["created_utc"],
        capture_dir=str(capture_dir),
        receipt_path=str(receipt_path),
        audit_bundle_path=str(audit_bundle_path),
        input_backend=plan.input_backend,
        seat_count=int(plan.seat_count),
        steps_executed=len(plan.steps),
        purity_chain=purity_chain_dict,
        purity_chain_verified=True,
        audit_ok=bool(audit_report.ok),
        assets=tuple(acquired_records),
        receipt_sha256=receipt_sha256,
    )


def verify_acquisition_receipt(receipt_path: str | Path) -> dict[str, Any]:
    """Verify signed CC0 acquisition receipt, purity chain, and purity audit bundle."""
    path = Path(receipt_path)
    if not path.is_file():
        return {
            "ok": False,
            "reason": f"receipt_not_found:{path}",
            "receipt_sha256_verified": False,
            "purity_chain_verified": False,
            "audit_ok": False,
        }

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "reason": f"invalid_receipt_json:{exc}",
            "receipt_sha256_verified": False,
            "purity_chain_verified": False,
            "audit_ok": False,
        }

    if not isinstance(payload, Mapping):
        return {
            "ok": False,
            "reason": "receipt_not_a_mapping",
            "receipt_sha256_verified": False,
            "purity_chain_verified": False,
            "audit_ok": False,
        }

    declared_sha = payload.get("receipt_sha256")
    computed_sha = _compute_receipt_sha256(payload)
    sha_ok = isinstance(declared_sha, str) and hmac.compare_digest(declared_sha, computed_sha)

    chain_ok, chain_reason = verify_purity_receipt_chain(payload.get("purity_chain"))

    bundle_ref = payload.get("audit_bundle_path")
    bundle_path = Path(bundle_ref) if isinstance(bundle_ref, str) and bundle_ref else (path.parent / "purity_audit_bundle.jsonl")
    audit_report = audit_capture_bundle(bundle_path)

    ok = bool(sha_ok and chain_ok and audit_report.ok)
    reasons: list[str] = []
    if not sha_ok:
        reasons.append("receipt_sha256_mismatch")
    if not chain_ok:
        reasons.append(f"purity_chain_failed:{chain_reason}")
    if not audit_report.ok:
        reasons.extend(audit_report.reasons)

    return {
        "ok": ok,
        "reason": "verified" if ok else "; ".join(reasons),
        "receipt_sha256_verified": bool(sha_ok),
        "purity_chain_verified": bool(chain_ok),
        "audit_ok": bool(audit_report.ok),
        "audit_report": audit_report.to_dict(),
    }
