"""Cryptographically signed cross-project co-swarm handoff engine for GeniusCapsuleV1.

Supports deterministic canonical JSON serialization, SHA-256 content digests
(``payload_sha256``), constant-time HMAC-SHA256 signing & verification
(``signature_hmac_sha256``) with multi-key ``key_id`` rotation, TTL/expiry
enforcement, and fail-closed System-0 secret/local-path airlock enforcement
on both export and import.

Pure Python 3.10+ stdlib + internal ``fractalpus.capsules`` imports.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.capsules.airlock import (
    AirlockAuditReport,
    CapsuleAirlockError,
    audit_capsule_airlock,
    enforce_capsule_airlock,
)
from fractalpus.capsules.genius_capsule_v1 import (
    GENIUS_CAPSULE_SCHEMA_VERSION,
    SIGNATURE_ALGORITHM,
    CapsuleValidationError,
    CapsuleVerificationResult,
    GeniusCapsuleError,
    GeniusCapsuleV1,
    canonical_json_bytes,
)
from fractalpus.capsules.genius_capsule_v1 import (
    verify_capsule as _verify_executable_capsule,
)
from fractalpus.capsules.handoff_integrity import (
    HandoffIntegrityReport,
    verify_shift_handoff_integrity,
)

__all__ = [
    "DEFAULT_KEYRING_ENV_VAR",
    "DEFAULT_SIGNING_KEY_ENV_VAR",
    "MAX_HANDOFF_JSON_BYTES",
    "MAX_HANDOFF_MD_BYTES",
    "SHIFT_HANDOFF_SCHEMA_VERSION",
    "CapsuleImportReceipt",
    "CapsuleVerificationError",
    "HandoffCapsuleV1",
    "HandoffIntegrityReport",
    "ShiftHandoffState",
    "export_capsule",
    "export_shift_handoff_capsule",
    "import_capsule",
    "import_shift_handoff_capsule",
    "inspect_handoff_capsule",
    "is_handoff_capsule_dict",
    "load_capsule",
    "reap_orphaned_staleness_locks",
    "resolve_signing_key",
    "save_capsule",
    "verify_capsule",
    "verify_shift_handoff_capsule",
    "verify_shift_handoff_integrity",
]

DEFAULT_SIGNING_KEY_ENV_VAR = "FRACTALPUS_CAPSULE_SIGNING_KEY"
DEFAULT_KEYRING_ENV_VAR = "FRACTALPUS_CAPSULE_KEYRING_JSON"
SHIFT_HANDOFF_SCHEMA_VERSION = "shift_handoff.v1"
MAX_HANDOFF_MD_BYTES = 64 * 1024
MAX_HANDOFF_JSON_BYTES = 128 * 1024


def reap_orphaned_staleness_locks(
    base_dir: str | Path,
    *,
    max_age_seconds: float = 300.0,
    now_ts: float | None = None,
) -> list[str]:
    """Remove stale or orphaned ``.staleness.lock`` files under ``base_dir``."""
    root = Path(base_dir)
    if not root.is_dir():
        return []
    now = time.time() if now_ts is None else float(now_ts)
    threshold = max(0.0, float(max_age_seconds))
    removed: list[str] = []
    candidates: set[Path] = set()
    try:
        for pattern in (".staleness.lock", "*.staleness.lock"):
            for match in root.rglob(pattern):
                if match.is_file():
                    candidates.add(match)
    except OSError:
        return removed
    for lock_path in sorted(candidates):
        try:
            age = now - lock_path.stat().st_mtime
        except OSError:
            continue
        if age >= threshold:
            try:
                lock_path.unlink()
                removed.append(str(lock_path))
            except OSError:
                continue
    return removed

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_PREFIX_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SAFE_DIR_RE = re.compile(r"[^A-Za-z0-9._-]+")

_HANDOFF_REQUIRED_FIELDS: tuple[str, ...] = (
    "schema_version",
    "capsule_id",
    "source_project",
    "target_project",
    "created_at_utc",
    "key_id",
    "scars",
    "calibration_priors",
    "smartscripts",
    "payload_sha256",
)


class CapsuleVerificationError(GeniusCapsuleError):
    """Raised when cryptographic, structural, expiry, or target verification fails."""

    def __init__(
        self,
        message: str,
        *,
        reasons: Sequence[str] = (),
        capsule_id: str = "",
    ) -> None:
        self.reasons: tuple[str, ...] = tuple(reasons)
        self.capsule_id: str = capsule_id
        super().__init__(message)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(value: str | datetime, field_name: str) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise CapsuleValidationError(f"{field_name} must be a non-empty ISO-8601 UTC string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise CapsuleValidationError(
            f"{field_name} is not a valid ISO-8601 UTC timestamp: {value!r}"
        ) from exc
    if parsed.tzinfo is None:
        raise CapsuleValidationError(f"{field_name} must include UTC timezone offset or 'Z'")
    return parsed.astimezone(timezone.utc)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _to_key_bytes(key: bytes | str) -> bytes:
    if isinstance(key, bytes):
        raw = key
    elif isinstance(key, str):
        raw = key.encode("utf-8")
    else:
        raise CapsuleVerificationError("Signing key must be bytes or str")
    if not raw:
        raise CapsuleVerificationError("Signing key must be non-empty")
    return raw


def _load_env_keyring(env_var: str = DEFAULT_KEYRING_ENV_VAR) -> dict[str, str]:
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CapsuleVerificationError(
            f"Invalid JSON in environment variable {env_var}: {exc}"
        ) from exc
    if not isinstance(parsed, Mapping):
        raise CapsuleVerificationError(
            f"Environment variable {env_var} must decode to a JSON object mapping key_id -> secret"
        )
    return {str(k): str(v) for k, v in parsed.items()}


def resolve_signing_key(
    *,
    key_id: str,
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    signing_key_env: str = DEFAULT_SIGNING_KEY_ENV_VAR,
    keyring_env: str = DEFAULT_KEYRING_ENV_VAR,
) -> bytes:
    """Resolve signing key bytes for *key_id* from explicit args or environment.

    Never uses hardcoded fallback secrets.
    """
    kid = str(key_id).strip()
    if not kid:
        raise CapsuleVerificationError("key_id must be a non-empty string")

    if keyring is not None:
        if kid not in keyring:
            raise CapsuleVerificationError(
                f"Unknown key_id {kid!r}: not present in keyring",
                reasons=(f"Unknown key_id {kid!r}",),
            )
        return _to_key_bytes(keyring[kid])

    if signing_key is not None:
        return _to_key_bytes(signing_key)

    env_ring = _load_env_keyring(keyring_env)
    if env_ring:
        if kid not in env_ring:
            raise CapsuleVerificationError(
                f"Unknown key_id {kid!r}: not present in {keyring_env}",
                reasons=(f"Unknown key_id {kid!r}",),
            )
        return _to_key_bytes(env_ring[kid])

    env_val = os.environ.get(signing_key_env, "")
    if env_val:
        return _to_key_bytes(env_val)

    raise CapsuleVerificationError(
        f"No signing key supplied for key_id {kid!r} (pass signing_key, keyring, or set {signing_key_env})",
        reasons=(f"Missing signing key for key_id {kid!r}",),
    )


def _atomic_write_json(dest: Path, data: Any) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    raw = text.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent),
        prefix=f".{dest.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return len(raw)


def is_handoff_capsule_dict(data: Mapping[str, Any]) -> bool:
    """Return True if *data* represents a cross-project co-swarm handoff capsule."""
    return (
        isinstance(data, Mapping)
        and "source_project" in data
        and "target_project" in data
        and "payload_sha256" in data
    )


@dataclass(frozen=True)
class ShiftHandoffState:
    """Schema-validated, lossless Shift N -> Parent -> Shift N+1 handoff state."""

    shift_index: int
    verified_ground_truth: dict[str, Any]
    active_runway: dict[str, Any]
    exact_cids: dict[str, Any]
    rotation_chain: tuple[str, ...] = ()
    schema_version: str = SHIFT_HANDOFF_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Serialize this shift handoff state to a deterministic JSON-compatible dict."""
        return {
            "schema_version": self.schema_version,
            "shift_index": self.shift_index,
            "verified_ground_truth": copy.deepcopy(self.verified_ground_truth),
            "active_runway": copy.deepcopy(self.active_runway),
            "exact_cids": copy.deepcopy(self.exact_cids),
            "rotation_chain": list(self.rotation_chain),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ShiftHandoffState:
        """Strictly parse and validate a ``ShiftHandoffState`` from a mapping."""
        if not isinstance(data, Mapping):
            raise CapsuleValidationError("shift_handoff must be a JSON object")

        schema_version = data.get("schema_version")
        if schema_version != SHIFT_HANDOFF_SCHEMA_VERSION:
            raise CapsuleValidationError(
                f"Unsupported shift_handoff schema_version {schema_version!r}; "
                f"expected {SHIFT_HANDOFF_SCHEMA_VERSION!r}"
            )

        if "shift_index" not in data:
            raise CapsuleValidationError("shift_handoff missing required field 'shift_index'")
        shift_index = data["shift_index"]
        if isinstance(shift_index, bool) or not isinstance(shift_index, int) or shift_index < 0:
            raise CapsuleValidationError(
                "shift_handoff.shift_index must be a non-negative integer"
            )

        for field_name in ("verified_ground_truth", "active_runway", "exact_cids"):
            if field_name not in data:
                raise CapsuleValidationError(
                    f"shift_handoff missing required field {field_name!r}"
                )
            if not isinstance(data[field_name], Mapping):
                raise CapsuleValidationError(
                    f"shift_handoff.{field_name} must be a JSON object"
                )

        raw_chain = data.get("rotation_chain", ())
        if isinstance(raw_chain, (str, bytes, bytearray)) or not isinstance(
            raw_chain, Sequence
        ):
            raise CapsuleValidationError(
                "shift_handoff.rotation_chain must be a sequence of non-empty strings"
            )
        chain: list[str] = []
        for idx, item in enumerate(raw_chain):
            if not isinstance(item, str) or not item.strip():
                raise CapsuleValidationError(
                    f"shift_handoff.rotation_chain[{idx}] must be a non-empty string"
                )
            chain.append(item)

        state = cls(
            shift_index=shift_index,
            verified_ground_truth=copy.deepcopy(dict(data["verified_ground_truth"])),
            active_runway=copy.deepcopy(dict(data["active_runway"])),
            exact_cids=copy.deepcopy(dict(data["exact_cids"])),
            rotation_chain=tuple(chain),
            schema_version=SHIFT_HANDOFF_SCHEMA_VERSION,
        )
        # Verify canonical JSON serializability (rejects NaN/Inf/non-JSON types).
        canonical_json_bytes(state.to_dict())
        return state


def _normalize_shift_handoff(
    shift_handoff: ShiftHandoffState | Mapping[str, Any],
) -> ShiftHandoffState:
    if isinstance(shift_handoff, ShiftHandoffState):
        return ShiftHandoffState.from_dict(shift_handoff.to_dict())
    if isinstance(shift_handoff, Mapping):
        return ShiftHandoffState.from_dict(shift_handoff)
    raise CapsuleValidationError(
        "shift_handoff must be a ShiftHandoffState or mapping"
    )


@dataclass(frozen=True)
class HandoffCapsuleV1:
    """Cryptographically signed, tamper-evident cross-project co-swarm handoff capsule.

    Carries distilled ``scars``, ``calibration_priors``, and portable
    ``smartscripts`` with provenance metadata, SHA-256 content digest
    (``payload_sha256``), and constant-time HMAC-SHA256 signature
    (``signature_hmac_sha256``).
    """

    schema_version: str
    capsule_id: str
    source_project: str
    target_project: str
    created_at_utc: str
    expires_at_utc: str | None
    key_id: str
    scars: tuple[dict[str, Any], ...]
    calibration_priors: dict[str, Any]
    smartscripts: tuple[dict[str, Any], ...]
    payload_sha256: str
    signature_algorithm: str = SIGNATURE_ALGORITHM
    signature_hmac_sha256: str | None = None
    airlock_attestation: dict[str, Any] | None = None
    shift_handoff: dict[str, Any] | None = None

    def canonical_payload_dict(self) -> dict[str, Any]:
        """Return canonical payload + provenance dict hashed into ``payload_sha256``."""
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "source_project": self.source_project,
            "target_project": self.target_project,
            "created_at_utc": self.created_at_utc,
            "expires_at_utc": self.expires_at_utc,
            "scars": [copy.deepcopy(s) for s in self.scars],
            "calibration_priors": copy.deepcopy(self.calibration_priors),
            "smartscripts": [copy.deepcopy(s) for s in self.smartscripts],
        }
        if self.shift_handoff is not None:
            payload["shift_handoff"] = copy.deepcopy(self.shift_handoff)
        return payload

    def signing_payload_dict(self) -> dict[str, Any]:
        """Return canonical envelope dict covered by ``signature_hmac_sha256``."""
        data = self.canonical_payload_dict()
        data["capsule_id"] = self.capsule_id
        data["key_id"] = self.key_id
        data["payload_sha256"] = self.payload_sha256
        data["signature_algorithm"] = self.signature_algorithm
        if self.airlock_attestation is not None:
            data["airlock_attestation"] = copy.deepcopy(self.airlock_attestation)
        return data

    def signing_payload_bytes(self) -> bytes:
        """Return canonical UTF-8 JSON bytes covered by ``signature_hmac_sha256``."""
        return canonical_json_bytes(self.signing_payload_dict())

    def to_dict(self) -> dict[str, Any]:
        """Serialize this capsule to a deterministic JSON-compatible dict."""
        data = self.signing_payload_dict()
        data["signature_hmac_sha256"] = self.signature_hmac_sha256
        return data

    def canonical_bytes(self) -> bytes:
        """Return deterministic canonical UTF-8 JSON bytes for this capsule."""
        return canonical_json_bytes(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HandoffCapsuleV1:
        """Strictly parse a ``HandoffCapsuleV1`` from a mapping."""
        if not isinstance(data, Mapping):
            raise CapsuleValidationError("Capsule payload must be a JSON object")
        missing = [k for k in _HANDOFF_REQUIRED_FIELDS if k not in data]
        if missing:
            raise CapsuleValidationError(
                f"Missing required handoff capsule fields: {missing}"
            )
        scars_raw = data["scars"]
        if not isinstance(scars_raw, Sequence) or isinstance(
            scars_raw, (str, bytes, bytearray)
        ):
            raise CapsuleValidationError("scars must be a list of JSON objects")
        scars: list[dict[str, Any]] = []
        for idx, item in enumerate(scars_raw):
            if not isinstance(item, Mapping):
                raise CapsuleValidationError(f"scars[{idx}] must be a JSON object")
            scars.append(copy.deepcopy(dict(item)))

        priors_raw = data["calibration_priors"]
        if not isinstance(priors_raw, Mapping):
            raise CapsuleValidationError("calibration_priors must be a JSON object")

        scripts_raw = data["smartscripts"]
        if not isinstance(scripts_raw, Sequence) or isinstance(
            scripts_raw, (str, bytes, bytearray)
        ):
            raise CapsuleValidationError("smartscripts must be a list of JSON objects")
        smartscripts: list[dict[str, Any]] = []
        for idx, item in enumerate(scripts_raw):
            if not isinstance(item, Mapping):
                raise CapsuleValidationError(f"smartscripts[{idx}] must be a JSON object")
            smartscripts.append(copy.deepcopy(dict(item)))

        expires_raw = data.get("expires_at_utc")
        if expires_raw is not None and not isinstance(expires_raw, str):
            raise CapsuleValidationError("expires_at_utc must be a string or null")

        sig_raw = data.get("signature_hmac_sha256")
        if sig_raw is not None and not isinstance(sig_raw, str):
            raise CapsuleValidationError("signature_hmac_sha256 must be a string or null")

        airlock_raw = data.get("airlock_attestation")
        if airlock_raw is not None and not isinstance(airlock_raw, Mapping):
            raise CapsuleValidationError("airlock_attestation must be a JSON object or null")

        shift_handoff_raw = data.get("shift_handoff")
        shift_handoff_dict: dict[str, Any] | None = None
        if shift_handoff_raw is not None:
            shift_handoff_dict = ShiftHandoffState.from_dict(shift_handoff_raw).to_dict()

        return cls(
            schema_version=str(data["schema_version"]),
            capsule_id=str(data["capsule_id"]),
            source_project=str(data["source_project"]),
            target_project=str(data["target_project"]),
            created_at_utc=str(data["created_at_utc"]),
            expires_at_utc=expires_raw,
            key_id=str(data["key_id"]),
            scars=tuple(scars),
            calibration_priors=copy.deepcopy(dict(priors_raw)),
            smartscripts=tuple(smartscripts),
            payload_sha256=str(data["payload_sha256"]),
            signature_algorithm=str(data.get("signature_algorithm", SIGNATURE_ALGORITHM)),
            signature_hmac_sha256=sig_raw,
            airlock_attestation=(
                copy.deepcopy(dict(airlock_raw)) if airlock_raw is not None else None
            ),
            shift_handoff=shift_handoff_dict,
        )


@dataclass(frozen=True)
class CapsuleImportReceipt:
    """Receipt returned by :func:`import_capsule` after verified import."""

    imported: bool
    status: str
    capsule_id: str
    source_project: str
    target_project: str
    key_id: str
    payload_sha256: str
    scars_count: int
    calibration_priors_count: int
    smartscripts_count: int
    imported_dir: str
    capsule_path: str
    scars_path: str
    calibration_priors_path: str
    smartscripts_path: str
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "imported": self.imported,
            "status": self.status,
            "capsule_id": self.capsule_id,
            "source_project": self.source_project,
            "target_project": self.target_project,
            "key_id": self.key_id,
            "payload_sha256": self.payload_sha256,
            "scars_count": self.scars_count,
            "calibration_priors_count": self.calibration_priors_count,
            "smartscripts_count": self.smartscripts_count,
            "imported_dir": self.imported_dir,
            "capsule_path": self.capsule_path,
            "scars_path": self.scars_path,
            "calibration_priors_path": self.calibration_priors_path,
            "smartscripts_path": self.smartscripts_path,
            "verified_at_utc": self.verified_at_utc,
        }


def save_capsule(
    capsule: HandoffCapsuleV1 | GeniusCapsuleV1,
    path: str | Path,
) -> int:
    """Atomically write *capsule* JSON to *path*."""
    return _atomic_write_json(Path(path), capsule.to_dict())


def load_capsule(path: str | Path) -> HandoffCapsuleV1 | GeniusCapsuleV1:
    """Load a ``HandoffCapsuleV1`` or ``GeniusCapsuleV1`` from a JSON file."""
    src = Path(path)
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CapsuleValidationError(f"Failed to load capsule from {src}: {exc}") from exc
    if not isinstance(data, Mapping):
        raise CapsuleValidationError(f"Capsule file {src} must contain a JSON object")
    if is_handoff_capsule_dict(data):
        return HandoffCapsuleV1.from_dict(data)
    return GeniusCapsuleV1.from_dict(data)


def export_capsule(
    *,
    source_project: str,
    target_project: str,
    scars: Sequence[Mapping[str, Any]] = (),
    calibration_priors: Mapping[str, Any] | None = None,
    smartscripts: Sequence[Mapping[str, Any]] = (),
    shift_handoff: ShiftHandoffState | Mapping[str, Any] | None = None,
    key_id: str = "default",
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    signing_key_env: str = DEFAULT_SIGNING_KEY_ENV_VAR,
    keyring_env: str = DEFAULT_KEYRING_ENV_VAR,
    created_at_utc: str | datetime | None = None,
    expires_at_utc: str | datetime | None = None,
    ttl_seconds: float | None = None,
    capsule_id: str | None = None,
    redact: bool = False,
    extra_airlock_patterns: Sequence[str] = (),
    output_path: str | Path | None = None,
) -> HandoffCapsuleV1:
    """Build, airlock-enforce, digest, HMAC-SHA256 sign, and optionally save a capsule."""
    src_proj = str(source_project).strip() if isinstance(source_project, str) else ""
    dst_proj = str(target_project).strip() if isinstance(target_project, str) else ""
    if not src_proj:
        raise CapsuleValidationError("source_project must be a non-empty string")
    if not dst_proj:
        raise CapsuleValidationError("target_project must be a non-empty string")

    kid = str(key_id).strip() if isinstance(key_id, str) else ""
    if not kid:
        raise CapsuleValidationError("key_id must be a non-empty string")

    if isinstance(scars, (str, bytes, bytearray)) or not isinstance(scars, Sequence):
        raise CapsuleValidationError("scars must be a sequence of mappings")
    scars_list: list[dict[str, Any]] = []
    for idx, item in enumerate(scars):
        if not isinstance(item, Mapping):
            raise CapsuleValidationError(f"scars[{idx}] must be a mapping")
        scars_list.append(copy.deepcopy(dict(item)))

    priors_dict: dict[str, Any] = {}
    if calibration_priors is not None:
        if not isinstance(calibration_priors, Mapping):
            raise CapsuleValidationError("calibration_priors must be a mapping")
        priors_dict = copy.deepcopy(dict(calibration_priors))

    if isinstance(smartscripts, (str, bytes, bytearray)) or not isinstance(
        smartscripts, Sequence
    ):
        raise CapsuleValidationError("smartscripts must be a sequence of mappings")
    scripts_list: list[dict[str, Any]] = []
    for idx, item in enumerate(smartscripts):
        if not isinstance(item, Mapping):
            raise CapsuleValidationError(f"smartscripts[{idx}] must be a mapping")
        scripts_list.append(copy.deepcopy(dict(item)))

    created_dt = (
        _parse_iso_utc(created_at_utc, "created_at_utc")
        if created_at_utc is not None
        else _utc_now()
    )
    created_str = _format_utc(created_dt)

    expires_str: str | None = None
    if expires_at_utc is not None and ttl_seconds is not None:
        raise CapsuleValidationError("Specify at most one of expires_at_utc or ttl_seconds")
    if expires_at_utc is not None:
        exp_dt = _parse_iso_utc(expires_at_utc, "expires_at_utc")
        if exp_dt <= created_dt:
            raise CapsuleValidationError("expires_at_utc must be strictly after created_at_utc")
        expires_str = _format_utc(exp_dt)
    elif ttl_seconds is not None:
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)) or ttl_seconds <= 0:
            raise CapsuleValidationError("ttl_seconds must be a positive number")
        expires_str = _format_utc(created_dt + timedelta(seconds=float(ttl_seconds)))

    shift_handoff_dict: dict[str, Any] | None = None
    if shift_handoff is not None:
        shift_handoff_dict = _normalize_shift_handoff(shift_handoff).to_dict()

    # Enforce System-0 secret & machine-local path airlock BEFORE signing or writing.
    raw_content: dict[str, Any] = {
        "source_project": src_proj,
        "target_project": dst_proj,
        "scars": scars_list,
        "calibration_priors": priors_dict,
        "smartscripts": scripts_list,
    }
    if shift_handoff_dict is not None:
        raw_content["shift_handoff"] = shift_handoff_dict
    clean_content, initial_report = enforce_capsule_airlock(
        raw_content,
        redact=redact,
        extra_patterns=extra_airlock_patterns,
    )
    final_report = audit_capsule_airlock(
        clean_content,
        extra_patterns=extra_airlock_patterns,
    )
    if not final_report.clean:
        raise CapsuleAirlockError(final_report)

    clean_shift_handoff: dict[str, Any] | None = None
    if "shift_handoff" in clean_content:
        clean_shift_handoff = ShiftHandoffState.from_dict(
            clean_content["shift_handoff"]
        ).to_dict()

    key_bytes = resolve_signing_key(
        key_id=kid,
        signing_key=signing_key,
        keyring=keyring,
        signing_key_env=signing_key_env,
        keyring_env=keyring_env,
    )

    canonical_payload: dict[str, Any] = {
        "schema_version": GENIUS_CAPSULE_SCHEMA_VERSION,
        "source_project": clean_content["source_project"],
        "target_project": clean_content["target_project"],
        "created_at_utc": created_str,
        "expires_at_utc": expires_str,
        "scars": clean_content["scars"],
        "calibration_priors": clean_content["calibration_priors"],
        "smartscripts": clean_content["smartscripts"],
    }
    if clean_shift_handoff is not None:
        canonical_payload["shift_handoff"] = clean_shift_handoff
    payload_sha256 = _sha256_hex(canonical_json_bytes(canonical_payload))
    eff_capsule_id = (
        str(capsule_id).strip()
        if capsule_id is not None and str(capsule_id).strip()
        else f"sha256:{payload_sha256}"
    )

    airlock_attestation = {
        "clean": True,
        "redacted": bool(redact and not initial_report.clean),
        "redactions_count": 0 if initial_report.clean else initial_report.findings_count,
        "audit_sha256": final_report.digest_sha256,
    }

    unsigned = HandoffCapsuleV1(
        schema_version=GENIUS_CAPSULE_SCHEMA_VERSION,
        capsule_id=eff_capsule_id,
        source_project=clean_content["source_project"],
        target_project=clean_content["target_project"],
        created_at_utc=created_str,
        expires_at_utc=expires_str,
        key_id=kid,
        scars=tuple(clean_content["scars"]),
        calibration_priors=clean_content["calibration_priors"],
        smartscripts=tuple(clean_content["smartscripts"]),
        payload_sha256=payload_sha256,
        signature_algorithm=SIGNATURE_ALGORITHM,
        signature_hmac_sha256=None,
        airlock_attestation=airlock_attestation,
        shift_handoff=clean_shift_handoff,
    )
    sig_hex = (
        hmac.new(key_bytes, unsigned.signing_payload_bytes(), hashlib.sha256)
        .hexdigest()
        .lower()
    )
    signed = HandoffCapsuleV1(
        schema_version=unsigned.schema_version,
        capsule_id=unsigned.capsule_id,
        source_project=unsigned.source_project,
        target_project=unsigned.target_project,
        created_at_utc=unsigned.created_at_utc,
        expires_at_utc=unsigned.expires_at_utc,
        key_id=unsigned.key_id,
        scars=unsigned.scars,
        calibration_priors=unsigned.calibration_priors,
        smartscripts=unsigned.smartscripts,
        payload_sha256=unsigned.payload_sha256,
        signature_algorithm=unsigned.signature_algorithm,
        signature_hmac_sha256=sig_hex,
        airlock_attestation=unsigned.airlock_attestation,
        shift_handoff=unsigned.shift_handoff,
    )

    if output_path is not None:
        save_capsule(signed, output_path)
    return signed


def _verify_handoff_capsule(
    capsule: HandoffCapsuleV1 | Mapping[str, Any],
    *,
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    signing_key_env: str = DEFAULT_SIGNING_KEY_ENV_VAR,
    keyring_env: str = DEFAULT_KEYRING_ENV_VAR,
    require_signature: bool = True,
    now_utc: str | datetime | None = None,
    extra_airlock_patterns: Sequence[str] = (),
) -> CapsuleVerificationResult:
    reasons: list[str] = []
    violations: list[dict[str, Any]] = []

    if isinstance(capsule, HandoffCapsuleV1):
        cap = capsule
    elif isinstance(capsule, Mapping):
        try:
            cap = HandoffCapsuleV1.from_dict(capsule)
        except CapsuleValidationError as exc:
            return CapsuleVerificationResult(
                valid=False,
                status="invalid_schema",
                reasons=(str(exc),),
                violations=(),
                capsule_id="",
                merkle_root="",
                arrival_tablet_bytes=0,
                signature_valid=False,
                hygiene_clean=False,
            )
    else:
        return CapsuleVerificationResult(
            valid=False,
            status="invalid_type",
            reasons=("capsule must be a HandoffCapsuleV1, GeniusCapsuleV1, or mapping",),
            violations=(),
            capsule_id="",
            merkle_root="",
            arrival_tablet_bytes=0,
            signature_valid=False,
            hygiene_clean=False,
        )

    # 1. Schema & provenance checks
    if cap.schema_version != GENIUS_CAPSULE_SCHEMA_VERSION:
        reasons.append(
            f"Unsupported schema_version {cap.schema_version!r}; expected {GENIUS_CAPSULE_SCHEMA_VERSION!r}"
        )
    if not cap.source_project.strip():
        reasons.append("source_project must be non-empty")
    if not cap.target_project.strip():
        reasons.append("target_project must be non-empty")
    if not cap.capsule_id.strip():
        reasons.append("capsule_id must be non-empty")
    if not cap.key_id.strip():
        reasons.append("key_id must be non-empty")
    if cap.shift_handoff is not None:
        try:
            ShiftHandoffState.from_dict(cap.shift_handoff)
        except CapsuleValidationError as exc:
            reasons.append(f"Invalid shift_handoff: {exc}")

    # 2. Issued-at & TTL/expiry checks
    now_dt = _parse_iso_utc(now_utc, "now_utc") if now_utc is not None else _utc_now()
    created_dt: datetime | None = None
    try:
        created_dt = _parse_iso_utc(cap.created_at_utc, "created_at_utc")
    except CapsuleValidationError as exc:
        reasons.append(str(exc))

    if cap.expires_at_utc is not None:
        try:
            expires_dt = _parse_iso_utc(cap.expires_at_utc, "expires_at_utc")
            if created_dt is not None and expires_dt <= created_dt:
                reasons.append("expires_at_utc must be strictly after created_at_utc")
            if now_dt >= expires_dt:
                reasons.append(
                    f"Capsule expired at {cap.expires_at_utc} (now={_format_utc(now_dt)})"
                )
        except CapsuleValidationError as exc:
            reasons.append(str(exc))

    # 3. System-0 Airlock audit (fail-closed EVEN IF signature is valid!)
    airlock_target: dict[str, Any] = {
        "source_project": cap.source_project,
        "target_project": cap.target_project,
        "scars": list(cap.scars),
        "calibration_priors": cap.calibration_priors,
        "smartscripts": list(cap.smartscripts),
    }
    if cap.shift_handoff is not None:
        airlock_target["shift_handoff"] = cap.shift_handoff
    airlock_report: AirlockAuditReport = audit_capsule_airlock(
        airlock_target,
        extra_patterns=extra_airlock_patterns,
    )
    hygiene_clean = airlock_report.clean
    if not hygiene_clean:
        violations.extend(f.to_dict() for f in airlock_report.findings)
        reasons.append(
            f"Airlock audit failed with {airlock_report.findings_count} finding(s)"
        )

    # 4. Canonical payload_sha256 check
    try:
        expected_digest = _sha256_hex(canonical_json_bytes(cap.canonical_payload_dict()))
        if not _HEX64_RE.match(cap.payload_sha256) or not hmac.compare_digest(
            expected_digest, cap.payload_sha256
        ):
            reasons.append("payload_sha256 mismatch")
        if _SHA256_PREFIX_RE.match(cap.capsule_id):
            expected_cid = f"sha256:{expected_digest}"
            if not hmac.compare_digest(expected_cid, cap.capsule_id):
                reasons.append("capsule_id digest mismatch")
    except CapsuleValidationError as exc:
        reasons.append(f"Canonical payload serialization failed: {exc}")

    # 5. Constant-time HMAC-SHA256 signature verification
    signature_valid = False
    if cap.signature_algorithm != SIGNATURE_ALGORITHM:
        reasons.append(f"Unsupported signature_algorithm {cap.signature_algorithm!r}")
    elif not cap.signature_hmac_sha256:
        if require_signature:
            reasons.append("Missing required signature_hmac_sha256")
    elif not _HEX64_RE.match(cap.signature_hmac_sha256):
        reasons.append("signature_hmac_sha256 must be lowercase 64-char hex")
    else:
        try:
            key_bytes = resolve_signing_key(
                key_id=cap.key_id,
                signing_key=signing_key,
                keyring=keyring,
                signing_key_env=signing_key_env,
                keyring_env=keyring_env,
            )
            expected_sig = (
                hmac.new(key_bytes, cap.signing_payload_bytes(), hashlib.sha256)
                .hexdigest()
                .lower()
            )
            if hmac.compare_digest(expected_sig, cap.signature_hmac_sha256):
                signature_valid = True
            else:
                reasons.append("HMAC-SHA256 signature verification failed")
        except CapsuleVerificationError as exc:
            reasons.append(str(exc))

    valid = len(reasons) == 0
    if valid:
        status = "valid"
    elif not hygiene_clean:
        status = "airlock_rejected"
    elif any("expired" in r.lower() for r in reasons):
        status = "expired"
    else:
        status = "invalid"

    return CapsuleVerificationResult(
        valid=valid,
        status=status,
        reasons=tuple(reasons),
        violations=tuple(violations),
        capsule_id=cap.capsule_id,
        merkle_root=cap.payload_sha256,
        arrival_tablet_bytes=len(cap.canonical_bytes()),
        signature_valid=signature_valid,
        hygiene_clean=hygiene_clean,
    )


def verify_capsule(
    capsule: HandoffCapsuleV1 | GeniusCapsuleV1 | Mapping[str, Any] | str | Path,
    *,
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    signing_key_env: str = DEFAULT_SIGNING_KEY_ENV_VAR,
    keyring_env: str = DEFAULT_KEYRING_ENV_VAR,
    require_signature: bool = True,
    now_utc: str | datetime | None = None,
    forbidden_patterns: Sequence[str] = (),
    extra_airlock_patterns: Sequence[str] = (),
    raise_on_error: bool = False,
) -> CapsuleVerificationResult:
    """Verify either a cross-project ``HandoffCapsuleV1`` or executable ``GeniusCapsuleV1``."""
    target: Any = capsule
    if isinstance(capsule, (str, Path)):
        try:
            target = load_capsule(capsule)
        except CapsuleValidationError as exc:
            result = CapsuleVerificationResult(
                valid=False,
                status="load_error",
                reasons=(str(exc),),
                violations=(),
                capsule_id="",
                merkle_root="",
                arrival_tablet_bytes=0,
                signature_valid=False,
                hygiene_clean=False,
            )
            if raise_on_error:
                raise CapsuleVerificationError(str(exc), reasons=result.reasons) from exc
            return result

    merged_patterns = tuple(forbidden_patterns) + tuple(extra_airlock_patterns)

    if isinstance(target, HandoffCapsuleV1) or (
        isinstance(target, Mapping) and is_handoff_capsule_dict(target)
    ):
        result = _verify_handoff_capsule(
            target,
            signing_key=signing_key,
            keyring=keyring,
            signing_key_env=signing_key_env,
            keyring_env=keyring_env,
            require_signature=require_signature,
            now_utc=now_utc,
            extra_airlock_patterns=merged_patterns,
        )
    else:
        resolved_key = signing_key
        if resolved_key is None and keyring is not None:
            sig = (
                target.signature
                if isinstance(target, GeniusCapsuleV1)
                else (target.get("signature") if isinstance(target, Mapping) else None)
            )
            kid = sig.get("key_id") if isinstance(sig, Mapping) else None
            if isinstance(kid, str) and kid in keyring:
                resolved_key = keyring[kid]
        result = _verify_executable_capsule(
            target,
            signing_key=resolved_key,
            require_signature=require_signature,
            forbidden_patterns=merged_patterns,
        )

    if raise_on_error and not result.valid:
        if not result.hygiene_clean and isinstance(target, (HandoffCapsuleV1, Mapping)):
            report = audit_capsule_airlock(target, extra_patterns=merged_patterns)
            if not report.clean:
                raise CapsuleAirlockError(report)
        raise CapsuleVerificationError(
            f"Capsule verification failed ({result.status}): {'; '.join(result.reasons)}",
            reasons=result.reasons,
            capsule_id=result.capsule_id,
        )
    return result


def import_capsule(
    source: HandoffCapsuleV1 | Mapping[str, Any] | str | Path,
    *,
    target_dir: str | Path,
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    signing_key_env: str = DEFAULT_SIGNING_KEY_ENV_VAR,
    keyring_env: str = DEFAULT_KEYRING_ENV_VAR,
    expected_target_project: str | None = None,
    now_utc: str | datetime | None = None,
    require_signature: bool = True,
    extra_airlock_patterns: Sequence[str] = (),
) -> CapsuleImportReceipt:
    """Verify and fail-closed airlock-import a ``HandoffCapsuleV1`` into *target_dir*.

    Rejects ANY capsule containing an unredacted secret or machine-local path
    fail-closed EVEN IF its cryptographic signature is valid.
    """
    if isinstance(source, (str, Path)):
        loaded = load_capsule(source)
        if not isinstance(loaded, HandoffCapsuleV1):
            raise CapsuleVerificationError(
                "import_capsule requires a cross-project HandoffCapsuleV1 payload"
            )
        cap = loaded
    elif isinstance(source, HandoffCapsuleV1):
        cap = source
    elif isinstance(source, Mapping):
        cap = HandoffCapsuleV1.from_dict(source)
    else:
        raise CapsuleVerificationError(
            "source must be a HandoffCapsuleV1, mapping, or file path"
        )

    # 1. Fail-closed System-0 Airlock FIRST (zero files written if unclean, even if signed!)
    airlock_target: dict[str, Any] = {
        "source_project": cap.source_project,
        "target_project": cap.target_project,
        "scars": list(cap.scars),
        "calibration_priors": cap.calibration_priors,
        "smartscripts": list(cap.smartscripts),
    }
    if cap.shift_handoff is not None:
        airlock_target["shift_handoff"] = cap.shift_handoff
    airlock_report = audit_capsule_airlock(
        airlock_target,
        extra_patterns=extra_airlock_patterns,
    )
    if not airlock_report.clean:
        raise CapsuleAirlockError(airlock_report)

    # 2. Cryptographic digest, HMAC-SHA256, schema, and expiry verification
    result = _verify_handoff_capsule(
        cap,
        signing_key=signing_key,
        keyring=keyring,
        signing_key_env=signing_key_env,
        keyring_env=keyring_env,
        require_signature=require_signature,
        now_utc=now_utc,
        extra_airlock_patterns=extra_airlock_patterns,
    )
    if not result.valid:
        raise CapsuleVerificationError(
            f"Capsule import rejected ({result.status}): {'; '.join(result.reasons)}",
            reasons=result.reasons,
            capsule_id=cap.capsule_id,
        )

    # 3. Target project binding check
    if (
        expected_target_project is not None
        and cap.target_project != expected_target_project.strip()
    ):
        raise CapsuleVerificationError(
            f"Capsule target_project {cap.target_project!r} does not match expected {expected_target_project!r}",
            reasons=(
                f"target_project mismatch: got {cap.target_project!r}, expected {expected_target_project!r}",
            ),
            capsule_id=cap.capsule_id,
        )

    # 4. Atomic materialization inside target_dir/.ops/capsules/imported/<safe_id>/
    safe_id = _SAFE_DIR_RE.sub("_", cap.capsule_id.replace("sha256:", ""))[:24] or "capsule"
    imported_dir = Path(target_dir) / ".ops" / "capsules" / "imported" / safe_id
    capsule_path = imported_dir / "capsule.json"
    scars_path = imported_dir / "scars.json"
    priors_path = imported_dir / "calibration_priors.json"
    scripts_path = imported_dir / "smartscripts.json"
    receipt_path = imported_dir / "import_receipt.json"

    verified_at = _format_utc(
        _parse_iso_utc(now_utc, "now_utc") if now_utc is not None else _utc_now()
    )

    _atomic_write_json(capsule_path, cap.to_dict())
    _atomic_write_json(scars_path, list(cap.scars))
    _atomic_write_json(priors_path, cap.calibration_priors)
    _atomic_write_json(scripts_path, list(cap.smartscripts))

    receipt = CapsuleImportReceipt(
        imported=True,
        status="imported",
        capsule_id=cap.capsule_id,
        source_project=cap.source_project,
        target_project=cap.target_project,
        key_id=cap.key_id,
        payload_sha256=cap.payload_sha256,
        scars_count=len(cap.scars),
        calibration_priors_count=len(cap.calibration_priors),
        smartscripts_count=len(cap.smartscripts),
        imported_dir=str(imported_dir),
        capsule_path=str(capsule_path),
        scars_path=str(scars_path),
        calibration_priors_path=str(priors_path),
        smartscripts_path=str(scripts_path),
        verified_at_utc=verified_at,
    )
    _atomic_write_json(receipt_path, receipt.to_dict())
    return receipt


def inspect_handoff_capsule(
    capsule: HandoffCapsuleV1 | Mapping[str, Any] | str | Path,
) -> dict[str, Any]:
    """Return a deterministic inspection summary for a ``HandoffCapsuleV1``."""
    if isinstance(capsule, (str, Path)):
        loaded = load_capsule(capsule)
        if not isinstance(loaded, HandoffCapsuleV1):
            raise CapsuleValidationError("Expected a HandoffCapsuleV1 for handoff inspect")
        cap = loaded
    elif isinstance(capsule, HandoffCapsuleV1):
        cap = capsule
    else:
        cap = HandoffCapsuleV1.from_dict(capsule)

    airlock_target: dict[str, Any] = {
        "source_project": cap.source_project,
        "target_project": cap.target_project,
        "scars": list(cap.scars),
        "calibration_priors": cap.calibration_priors,
        "smartscripts": list(cap.smartscripts),
    }
    if cap.shift_handoff is not None:
        airlock_target["shift_handoff"] = cap.shift_handoff
    airlock_report = audit_capsule_airlock(airlock_target)
    summary: dict[str, Any] = {
        "schema_version": cap.schema_version,
        "capsule_id": cap.capsule_id,
        "source_project": cap.source_project,
        "target_project": cap.target_project,
        "created_at_utc": cap.created_at_utc,
        "expires_at_utc": cap.expires_at_utc,
        "key_id": cap.key_id,
        "signed": bool(cap.signature_hmac_sha256),
        "signature_algorithm": cap.signature_algorithm,
        "payload_sha256": cap.payload_sha256,
        "scars_count": len(cap.scars),
        "calibration_priors_keys": sorted(cap.calibration_priors.keys()),
        "smartscripts_count": len(cap.smartscripts),
        "airlock_clean": airlock_report.clean,
        "airlock_findings_count": airlock_report.findings_count,
    }
    if cap.shift_handoff is not None:
        summary["shift_handoff_schema_version"] = cap.shift_handoff.get("schema_version")
        summary["shift_index"] = cap.shift_handoff.get("shift_index")
    return summary


def export_shift_handoff_capsule(
    shift_handoff: ShiftHandoffState | Mapping[str, Any],
    *,
    source_project: str = "fractalpus",
    target_project: str = "fractalpus",
    scars: Sequence[Mapping[str, Any]] = (),
    calibration_priors: Mapping[str, Any] | None = None,
    smartscripts: Sequence[Mapping[str, Any]] = (),
    key_id: str = "default",
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    signing_key_env: str = DEFAULT_SIGNING_KEY_ENV_VAR,
    keyring_env: str = DEFAULT_KEYRING_ENV_VAR,
    created_at_utc: str | datetime | None = None,
    expires_at_utc: str | datetime | None = None,
    ttl_seconds: float | None = None,
    capsule_id: str | None = None,
    redact: bool = False,
    extra_airlock_patterns: Sequence[str] = (),
    output_path: str | Path | None = None,
) -> HandoffCapsuleV1:
    """Validate a ``ShiftHandoffState``, enforce fail-closed airlock, and export a signed capsule."""
    validated_state = _normalize_shift_handoff(shift_handoff)
    return export_capsule(
        source_project=source_project,
        target_project=target_project,
        scars=scars,
        calibration_priors=calibration_priors,
        smartscripts=smartscripts,
        shift_handoff=validated_state,
        key_id=key_id,
        signing_key=signing_key,
        keyring=keyring,
        signing_key_env=signing_key_env,
        keyring_env=keyring_env,
        created_at_utc=created_at_utc,
        expires_at_utc=expires_at_utc,
        ttl_seconds=ttl_seconds,
        capsule_id=capsule_id,
        redact=redact,
        extra_airlock_patterns=extra_airlock_patterns,
        output_path=output_path,
    )


def verify_shift_handoff_capsule(
    capsule: HandoffCapsuleV1 | Mapping[str, Any] | str | Path,
    *,
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    signing_key_env: str = DEFAULT_SIGNING_KEY_ENV_VAR,
    keyring_env: str = DEFAULT_KEYRING_ENV_VAR,
    require_signature: bool = True,
    now_utc: str | datetime | None = None,
    forbidden_patterns: Sequence[str] = (),
    extra_airlock_patterns: Sequence[str] = (),
    raise_on_error: bool = False,
) -> CapsuleVerificationResult:
    """Verify a ``HandoffCapsuleV1`` and require a schema-valid ``shift_handoff`` payload."""
    merged_patterns = tuple(forbidden_patterns) + tuple(extra_airlock_patterns)

    target: Any = capsule
    if isinstance(capsule, (str, Path)):
        try:
            target = load_capsule(capsule)
        except CapsuleValidationError as exc:
            result = CapsuleVerificationResult(
                valid=False,
                status="load_error",
                reasons=(str(exc),),
                violations=(),
                capsule_id="",
                merkle_root="",
                arrival_tablet_bytes=0,
                signature_valid=False,
                hygiene_clean=False,
            )
            if raise_on_error:
                raise CapsuleVerificationError(str(exc), reasons=result.reasons) from exc
            return result

    if isinstance(target, HandoffCapsuleV1):
        cap: HandoffCapsuleV1 | None = target
    elif isinstance(target, Mapping) and is_handoff_capsule_dict(target):
        try:
            cap = HandoffCapsuleV1.from_dict(target)
        except CapsuleValidationError as exc:
            result = CapsuleVerificationResult(
                valid=False,
                status="invalid_schema",
                reasons=(str(exc),),
                violations=(),
                capsule_id="",
                merkle_root="",
                arrival_tablet_bytes=0,
                signature_valid=False,
                hygiene_clean=False,
            )
            if raise_on_error:
                raise CapsuleVerificationError(str(exc), reasons=result.reasons) from exc
            return result
    else:
        result = CapsuleVerificationResult(
            valid=False,
            status="invalid_type",
            reasons=("verify_shift_handoff_capsule requires a HandoffCapsuleV1 payload",),
            violations=(),
            capsule_id="",
            merkle_root="",
            arrival_tablet_bytes=0,
            signature_valid=False,
            hygiene_clean=False,
        )
        if raise_on_error:
            raise CapsuleVerificationError(result.reasons[0], reasons=result.reasons)
        return result

    base_result = _verify_handoff_capsule(
        cap,
        signing_key=signing_key,
        keyring=keyring,
        signing_key_env=signing_key_env,
        keyring_env=keyring_env,
        require_signature=require_signature,
        now_utc=now_utc,
        extra_airlock_patterns=merged_patterns,
    )

    extra_reasons: list[str] = []
    if cap.shift_handoff is None:
        extra_reasons.append("Missing required shift_handoff payload")
    else:
        try:
            ShiftHandoffState.from_dict(cap.shift_handoff)
            integrity_report = verify_shift_handoff_integrity(
                cap.to_dict(),
                previous_timestamp_utc=cap.created_at_utc,
            )
            if not integrity_report.ok:
                extra_reasons.extend(integrity_report.violations)
        except CapsuleValidationError as exc:
            extra_reasons.append(f"Invalid shift_handoff: {exc}")

    if extra_reasons:
        reasons = tuple(list(base_result.reasons) + extra_reasons)
        status = (
            base_result.status
            if not base_result.valid
            else "invalid_schema"
        )
        result = CapsuleVerificationResult(
            valid=False,
            status=status,
            reasons=reasons,
            violations=base_result.violations,
            capsule_id=base_result.capsule_id,
            merkle_root=base_result.merkle_root,
            arrival_tablet_bytes=base_result.arrival_tablet_bytes,
            signature_valid=base_result.signature_valid,
            hygiene_clean=base_result.hygiene_clean,
        )
    else:
        result = base_result

    if raise_on_error and not result.valid:
        if not result.hygiene_clean:
            airlock_target: dict[str, Any] = {
                "source_project": cap.source_project,
                "target_project": cap.target_project,
                "scars": list(cap.scars),
                "calibration_priors": cap.calibration_priors,
                "smartscripts": list(cap.smartscripts),
            }
            if cap.shift_handoff is not None:
                airlock_target["shift_handoff"] = cap.shift_handoff
            report = audit_capsule_airlock(airlock_target, extra_patterns=merged_patterns)
            if not report.clean:
                raise CapsuleAirlockError(report)
        raise CapsuleVerificationError(
            f"Shift handoff capsule verification failed ({result.status}): "
            f"{'; '.join(result.reasons)}",
            reasons=result.reasons,
            capsule_id=result.capsule_id,
        )
    return result


def import_shift_handoff_capsule(
    source: HandoffCapsuleV1 | Mapping[str, Any] | str | Path,
    *,
    target_dir: str | Path,
    signing_key: bytes | str | None = None,
    keyring: Mapping[str, bytes | str] | None = None,
    signing_key_env: str = DEFAULT_SIGNING_KEY_ENV_VAR,
    keyring_env: str = DEFAULT_KEYRING_ENV_VAR,
    expected_target_project: str | None = None,
    now_utc: str | datetime | None = None,
    require_signature: bool = True,
    extra_airlock_patterns: Sequence[str] = (),
) -> tuple[CapsuleImportReceipt, ShiftHandoffState]:
    """Verify and import a shift handoff capsule, writing ``shift_handoff.json`` into ``imported_dir``."""
    if isinstance(source, (str, Path)):
        loaded = load_capsule(source)
        if not isinstance(loaded, HandoffCapsuleV1):
            raise CapsuleVerificationError(
                "import_shift_handoff_capsule requires a HandoffCapsuleV1 payload"
            )
        cap = loaded
    elif isinstance(source, HandoffCapsuleV1):
        cap = source
    elif isinstance(source, Mapping):
        cap = HandoffCapsuleV1.from_dict(source)
    else:
        raise CapsuleVerificationError(
            "source must be a HandoffCapsuleV1, mapping, or file path"
        )

    if cap.shift_handoff is None:
        raise CapsuleVerificationError(
            "Shift handoff capsule import rejected: missing required shift_handoff payload",
            reasons=("Missing required shift_handoff payload",),
            capsule_id=cap.capsule_id,
        )
    state = ShiftHandoffState.from_dict(cap.shift_handoff)

    receipt = import_capsule(
        cap,
        target_dir=target_dir,
        signing_key=signing_key,
        keyring=keyring,
        signing_key_env=signing_key_env,
        keyring_env=keyring_env,
        expected_target_project=expected_target_project,
        now_utc=now_utc,
        require_signature=require_signature,
        extra_airlock_patterns=extra_airlock_patterns,
    )
    shift_handoff_path = Path(receipt.imported_dir) / "shift_handoff.json"
    _atomic_write_json(shift_handoff_path, state.to_dict())
    return receipt, state
