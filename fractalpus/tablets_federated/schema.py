"""Pure-stdlib schemas, content addressing, and budget validation for C5 Arrival Tablets."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

TABLET_SCHEMA_VERSION = "1.0"
MAX_TABLET_BYTES = 4096
CAPSULE_KIND = "domain_pack_c5_arrival_tablet"
DOMAIN_PACK_KINDS: tuple[str, ...] = (
    "video_ffmpeg_webgpu",
    "ml_cuda",
    "cad_3d",
    "game_engine",
    "general",
)
CANONICAL_PROVENANCES: frozenset[str] = frozenset(
    {"live_execution", "dry_run", "synthetic_test"}
)
SIGNATURE_SCHEMES: tuple[str, ...] = ("hmac-sha256", "ed25519-envelope")

__all__ = [
    "CANONICAL_PROVENANCES",
    "CAPSULE_KIND",
    "DOMAIN_PACK_KINDS",
    "MAX_TABLET_BYTES",
    "SIGNATURE_SCHEMES",
    "TABLET_SCHEMA_VERSION",
    "DomainPackTablet",
    "SignedTabletCapsule",
    "TabletBudgetError",
    "TabletExportReceipt",
    "TabletImportReceipt",
    "TabletSchemaError",
    "canonical_json_bytes",
    "canonical_json_str",
    "compute_capsule_id",
    "compute_tablet_id",
    "parse_iso_utc",
    "utc_now_iso",
    "validate_tablet_budget",
]

_SHA256_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_ISO_UTC_RE = re.compile(
    r"^(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})T"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?:\.(?P<frac>\d{1,6}))?Z$"
)

_REQUIRED_TABLET_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "tablet_id",
        "domain_pack",
        "title",
        "version",
        "publisher_id",
        "created_utc",
        "expiry_utc",
        "invariants",
        "pitfalls",
        "checklist",
        "verifier_hints",
        "tags",
    }
)

_REQUIRED_CAPSULE_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "capsule_kind",
        "capsule_id",
        "tablet_id",
        "domain_pack",
        "publisher_id",
        "created_utc",
        "expiry_utc",
        "min_fractalpus_version",
        "parent_capsule_ids",
        "tablet",
        "proof_certificate",
        "leakage_attestation_digest",
        "signature_scheme",
    }
)


class TabletSchemaError(ValueError):
    """Raised when a domain-pack tablet, capsule, or receipt fails schema validation."""


class TabletBudgetError(TabletSchemaError):
    """Raised when a domain-pack tablet meets or exceeds the strict byte budget."""


def utc_now_iso() -> str:
    """Return the current UTC timestamp formatted as ``YYYY-MM-DDTHH:MM:SSZ``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(ts: Any, field_name: str = "timestamp") -> datetime:
    """Parse a strict ISO-8601 UTC timestamp string ending in ``Z``."""
    if not isinstance(ts, str) or not ts:
        raise TabletSchemaError(
            f"{field_name} must be a non-empty ISO-8601 UTC string ending in 'Z'"
        )
    match = _ISO_UTC_RE.match(ts)
    if not match:
        raise TabletSchemaError(
            f"{field_name} must be a strict ISO-8601 UTC timestamp ending in 'Z'"
        )
    frac = match.group("frac")
    microsecond = int(frac.ljust(6, "0")) if frac is not None else 0
    try:
        return datetime(
            year=int(match.group("year")),
            month=int(match.group("month")),
            day=int(match.group("day")),
            hour=int(match.group("hour")),
            minute=int(match.group("minute")),
            second=int(match.group("second")),
            microsecond=microsecond,
            tzinfo=timezone.utc,
        )
    except ValueError as exc:
        raise TabletSchemaError(
            f"{field_name} is not a valid calendar UTC timestamp: {exc}"
        ) from exc


def canonical_json_str(obj: Any) -> str:
    """Serialize ``obj`` as deterministic canonical JSON text."""
    try:
        return json.dumps(
            obj,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise TabletSchemaError(
            f"Value is not canonical JSON serializable: {exc}"
        ) from exc


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize ``obj`` as deterministic UTF-8 canonical JSON bytes."""
    return canonical_json_str(obj).encode("utf-8")


def _compute_sha256_id(body: Mapping[str, Any], label: str) -> str:
    if not isinstance(body, Mapping):
        raise TabletSchemaError(f"{label} must be a mapping")
    digest = hashlib.sha256(canonical_json_bytes(dict(body))).hexdigest()
    return f"sha256:{digest}"


def compute_tablet_id(unsigned_body: Mapping[str, Any]) -> str:
    """Compute the SHA-256 content-addressed tablet identifier."""
    return _compute_sha256_id(unsigned_body, "unsigned_body")


def compute_capsule_id(canonical_body: Mapping[str, Any]) -> str:
    """Compute the SHA-256 content-addressed capsule identifier."""
    return _compute_sha256_id(canonical_body, "canonical_body")


def validate_tablet_budget(
    obj_or_bytes: Any,
    *,
    max_bytes: int = MAX_TABLET_BYTES,
) -> int:
    """Validate that serialized size is strictly less than ``max_bytes``."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise TabletSchemaError("max_bytes must be a positive integer")
    if isinstance(obj_or_bytes, (bytes, bytearray)):
        byte_len = len(obj_or_bytes)
    elif isinstance(obj_or_bytes, str):
        byte_len = len(obj_or_bytes.encode("utf-8"))
    elif isinstance(obj_or_bytes, DomainPackTablet):
        byte_len = len(obj_or_bytes.canonical_bytes())
    else:
        byte_len = len(canonical_json_bytes(obj_or_bytes))
    if byte_len >= max_bytes:
        raise TabletBudgetError(
            f"Tablet size {byte_len} bytes exceeds strict budget (< {max_bytes} bytes)"
        )
    return byte_len


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TabletSchemaError(f"{field_name} must be a non-empty string")
    return value


def _require_optional_str(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TabletSchemaError(f"{field_name} must be a string or None")
    return value


def _require_str_tuple(
    value: Any,
    field_name: str,
    *,
    allow_empty: bool = True,
) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise TabletSchemaError(f"{field_name} must be a sequence of non-empty strings")
    if not allow_empty and len(value) == 0:
        raise TabletSchemaError(
            f"{field_name} must be a non-empty sequence of non-empty strings"
        )
    items: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise TabletSchemaError(f"{field_name}[{idx}] must be a non-empty string")
        items.append(item)
    return tuple(items)


def _require_sha256_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not _SHA256_ID_RE.match(value):
        raise TabletSchemaError(f"{field_name} must match 'sha256:<64-lowercase-hex>'")
    return value


def _validate_mapping_copy(value: Any, field_name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TabletSchemaError(f"{field_name} must be a mapping")
    copied = copy.deepcopy(dict(value))
    canonical_json_bytes(copied)
    return copied


def _validate_signature_dict(
    signature: Any,
    expected_scheme: str,
) -> dict[str, Any]:
    if not isinstance(signature, Mapping):
        raise TabletSchemaError("signature must be a mapping")
    copied = copy.deepcopy(dict(signature))
    canonical_json_bytes(copied)
    alg = copied.get("algorithm")
    if not isinstance(alg, str) or alg not in SIGNATURE_SCHEMES:
        raise TabletSchemaError(
            f"signature.algorithm must be one of {SIGNATURE_SCHEMES}"
        )
    if alg != expected_scheme:
        raise TabletSchemaError(
            f"signature.algorithm ({alg!r}) does not match signature_scheme ({expected_scheme!r})"
        )
    _require_non_empty_str(copied.get("key_id"), "signature.key_id")
    sig_hex = copied.get("sig_hex")
    if (
        not isinstance(sig_hex, str)
        or not sig_hex
        or len(sig_hex) % 2 != 0
        or not _HEX_RE.match(sig_hex)
    ):
        raise TabletSchemaError("signature.sig_hex must be a non-empty even-length hex string")
    return copied


@dataclass(frozen=True)
class DomainPackTablet:
    """Compact (< 4096 bytes) content-addressed C5 Arrival Tablet for a domain pack."""

    schema_version: str
    tablet_id: str
    domain_pack: str
    title: str
    version: str
    publisher_id: str
    created_utc: str
    expiry_utc: str
    invariants: tuple[str, ...]
    pitfalls: tuple[str, ...]
    checklist: tuple[str, ...]
    verifier_hints: tuple[str, ...]
    tags: tuple[str, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    def unsigned_body(self) -> dict[str, Any]:
        """Return a deep-copied unsigned body mapping excluding ``tablet_id``."""
        return {
            "schema_version": self.schema_version,
            "domain_pack": self.domain_pack,
            "title": self.title,
            "version": self.version,
            "publisher_id": self.publisher_id,
            "created_utc": self.created_utc,
            "expiry_utc": self.expiry_utc,
            "invariants": list(self.invariants),
            "pitfalls": list(self.pitfalls),
            "checklist": list(self.checklist),
            "verifier_hints": list(self.verifier_hints),
            "tags": list(self.tags),
            "metadata": copy.deepcopy(self.metadata),
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full tablet including ``tablet_id``."""
        data = self.unsigned_body()
        data["tablet_id"] = self.tablet_id
        return data

    def to_canonical_json(self) -> str:
        """Serialize the full tablet as canonical JSON text."""
        return canonical_json_str(self.to_dict())

    def canonical_bytes(self) -> bytes:
        """Serialize the full tablet as deterministic UTF-8 canonical JSON bytes."""
        return canonical_json_bytes(self.to_dict())

    def byte_size(self) -> int:
        """Return the serialized canonical UTF-8 byte length of this tablet."""
        return len(self.canonical_bytes())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DomainPackTablet:
        """Strictly parse, validate, hash-check, and budget-check a tablet mapping."""
        if not isinstance(data, Mapping):
            raise TabletSchemaError("Tablet data must be a mapping")
        missing = sorted(k for k in _REQUIRED_TABLET_KEYS if k not in data)
        if missing:
            raise TabletSchemaError(
                f"Missing required tablet keys: {', '.join(missing)}"
            )

        schema_version = data.get("schema_version")
        if schema_version != TABLET_SCHEMA_VERSION:
            raise TabletSchemaError(
                f"schema_version must equal {TABLET_SCHEMA_VERSION!r}"
            )
        domain_pack = data.get("domain_pack")
        if not isinstance(domain_pack, str) or domain_pack not in DOMAIN_PACK_KINDS:
            raise TabletSchemaError(
                f"domain_pack must be one of {DOMAIN_PACK_KINDS}"
            )
        title = _require_non_empty_str(data.get("title"), "title")
        version = _require_non_empty_str(data.get("version"), "version")
        publisher_id = _require_non_empty_str(data.get("publisher_id"), "publisher_id")

        created_utc = data.get("created_utc")
        expiry_utc = data.get("expiry_utc")
        created_dt = parse_iso_utc(created_utc, "created_utc")
        expiry_dt = parse_iso_utc(expiry_utc, "expiry_utc")
        if expiry_dt <= created_dt:
            raise TabletSchemaError("expiry_utc must be strictly after created_utc")

        invariants = _require_str_tuple(
            data.get("invariants"), "invariants", allow_empty=False
        )
        pitfalls = _require_str_tuple(data.get("pitfalls"), "pitfalls", allow_empty=True)
        checklist = _require_str_tuple(
            data.get("checklist"), "checklist", allow_empty=True
        )
        verifier_hints = _require_str_tuple(
            data.get("verifier_hints"), "verifier_hints", allow_empty=True
        )
        tags = _require_str_tuple(data.get("tags"), "tags", allow_empty=True)
        metadata = _validate_mapping_copy(data.get("metadata", {}), "metadata")

        tablet_id = _require_sha256_id(data.get("tablet_id"), "tablet_id")

        unsigned = {
            "schema_version": TABLET_SCHEMA_VERSION,
            "domain_pack": domain_pack,
            "title": title,
            "version": version,
            "publisher_id": publisher_id,
            "created_utc": created_utc,
            "expiry_utc": expiry_utc,
            "invariants": list(invariants),
            "pitfalls": list(pitfalls),
            "checklist": list(checklist),
            "verifier_hints": list(verifier_hints),
            "tags": list(tags),
            "metadata": copy.deepcopy(metadata),
        }
        expected_id = compute_tablet_id(unsigned)
        if tablet_id != expected_id:
            raise TabletSchemaError(
                f"tablet_id mismatch: expected {expected_id}, got {tablet_id}"
            )

        full_dict = dict(unsigned)
        full_dict["tablet_id"] = tablet_id
        validate_tablet_budget(full_dict, max_bytes=MAX_TABLET_BYTES)

        return cls(
            schema_version=TABLET_SCHEMA_VERSION,
            tablet_id=tablet_id,
            domain_pack=domain_pack,
            title=title,
            version=version,
            publisher_id=publisher_id,
            created_utc=created_utc,
            expiry_utc=expiry_utc,
            invariants=invariants,
            pitfalls=pitfalls,
            checklist=checklist,
            verifier_hints=verifier_hints,
            tags=tags,
            metadata=metadata,
        )

    @classmethod
    def create(
        cls,
        *,
        domain_pack: str,
        title: str,
        publisher_id: str,
        invariants: Sequence[str],
        pitfalls: Sequence[str] = (),
        checklist: Sequence[str] = (),
        verifier_hints: Sequence[str] = (),
        tags: Sequence[str] = (),
        version: str = "1.0.0",
        created_utc: str | None = None,
        expiry_utc: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        max_bytes: int = MAX_TABLET_BYTES,
    ) -> DomainPackTablet:
        """Create, content-address, and budget-validate a new ``DomainPackTablet``."""
        if not isinstance(domain_pack, str) or domain_pack not in DOMAIN_PACK_KINDS:
            raise TabletSchemaError(
                f"domain_pack must be one of {DOMAIN_PACK_KINDS}"
            )
        title_val = _require_non_empty_str(title, "title")
        version_val = _require_non_empty_str(version, "version")
        publisher_val = _require_non_empty_str(publisher_id, "publisher_id")

        created_str = utc_now_iso() if created_utc is None else created_utc
        created_dt = parse_iso_utc(created_str, "created_utc")
        if expiry_utc is None:
            expiry_str = (created_dt + timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            expiry_str = expiry_utc
        expiry_dt = parse_iso_utc(expiry_str, "expiry_utc")
        if expiry_dt <= created_dt:
            raise TabletSchemaError("expiry_utc must be strictly after created_utc")

        inv_tuple = _require_str_tuple(invariants, "invariants", allow_empty=False)
        pit_tuple = _require_str_tuple(pitfalls, "pitfalls", allow_empty=True)
        chk_tuple = _require_str_tuple(checklist, "checklist", allow_empty=True)
        hint_tuple = _require_str_tuple(
            verifier_hints, "verifier_hints", allow_empty=True
        )
        tag_tuple = _require_str_tuple(tags, "tags", allow_empty=True)
        meta_dict = (
            {} if metadata is None else _validate_mapping_copy(metadata, "metadata")
        )

        unsigned = {
            "schema_version": TABLET_SCHEMA_VERSION,
            "domain_pack": domain_pack,
            "title": title_val,
            "version": version_val,
            "publisher_id": publisher_val,
            "created_utc": created_str,
            "expiry_utc": expiry_str,
            "invariants": list(inv_tuple),
            "pitfalls": list(pit_tuple),
            "checklist": list(chk_tuple),
            "verifier_hints": list(hint_tuple),
            "tags": list(tag_tuple),
            "metadata": copy.deepcopy(meta_dict),
        }
        tablet_id = compute_tablet_id(unsigned)
        full_dict = dict(unsigned)
        full_dict["tablet_id"] = tablet_id
        validate_tablet_budget(full_dict, max_bytes=max_bytes)

        return cls(
            schema_version=TABLET_SCHEMA_VERSION,
            tablet_id=tablet_id,
            domain_pack=domain_pack,
            title=title_val,
            version=version_val,
            publisher_id=publisher_val,
            created_utc=created_str,
            expiry_utc=expiry_str,
            invariants=inv_tuple,
            pitfalls=pit_tuple,
            checklist=chk_tuple,
            verifier_hints=hint_tuple,
            tags=tag_tuple,
            metadata=meta_dict,
        )


@dataclass(frozen=True)
class SignedTabletCapsule:
    """Signed proof-carrying envelope wrapping a single ``DomainPackTablet``."""

    schema_version: str
    capsule_kind: str
    capsule_id: str
    tablet_id: str
    domain_pack: str
    publisher_id: str
    created_utc: str
    expiry_utc: str
    min_fractalpus_version: str
    parent_capsule_ids: tuple[str, ...]
    tablet: dict[str, Any]
    proof_certificate: dict[str, Any]
    leakage_attestation_digest: str
    signature_scheme: str
    signature: dict[str, Any] | None = None

    def canonical_body(self) -> dict[str, Any]:
        """Return canonical payload excluding ``capsule_id`` and ``signature``."""
        return {
            "schema_version": self.schema_version,
            "capsule_kind": self.capsule_kind,
            "tablet_id": self.tablet_id,
            "domain_pack": self.domain_pack,
            "publisher_id": self.publisher_id,
            "created_utc": self.created_utc,
            "expiry_utc": self.expiry_utc,
            "min_fractalpus_version": self.min_fractalpus_version,
            "parent_capsule_ids": list(self.parent_capsule_ids),
            "tablet": copy.deepcopy(self.tablet),
            "proof_certificate": copy.deepcopy(self.proof_certificate),
            "leakage_attestation_digest": self.leakage_attestation_digest,
            "signature_scheme": self.signature_scheme,
        }

    def signing_bytes(self) -> bytes:
        """Return canonical UTF-8 JSON bytes covered by the detached signature."""
        payload = self.canonical_body()
        payload["capsule_id"] = self.capsule_id
        return canonical_json_bytes(payload)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full capsule including ``capsule_id`` and ``signature``."""
        data = self.canonical_body()
        data["capsule_id"] = self.capsule_id
        data["signature"] = (
            copy.deepcopy(self.signature) if self.signature is not None else None
        )
        return data

    def to_canonical_json(self) -> str:
        """Serialize the full capsule as canonical JSON text."""
        return canonical_json_str(self.to_dict())

    def byte_size(self) -> int:
        """Return the serialized canonical UTF-8 byte length of this capsule."""
        return len(canonical_json_bytes(self.to_dict()))

    def to_proof_capsule_dict(self) -> dict[str, Any]:
        """Return a mapping compatible with ``ProofCarryingCapsule.from_dict``."""
        tablet_bytes = canonical_json_bytes(self.tablet)
        tablet_digest = f"sha256:{hashlib.sha256(tablet_bytes).hexdigest()}"
        cert = copy.deepcopy(self.proof_certificate)
        cert.setdefault("capsule_kind", self.capsule_kind)
        cert.setdefault("tablet_id", self.tablet_id)
        cert.setdefault("domain_pack", self.domain_pack)
        cert.setdefault("tablet_sha256", tablet_digest)
        cert.setdefault("tablet_byte_size", len(tablet_bytes))
        cert.setdefault("signature_scheme", self.signature_scheme)
        primitive_record: dict[str, Any] = {
            "primitive_id": self.tablet_id,
            "kind": self.capsule_kind,
            "domain_pack": self.domain_pack,
            "title": str(self.tablet.get("title", "")),
            "version": str(self.tablet.get("version", "")),
            "tablet_sha256": tablet_digest,
            "byte_size": len(tablet_bytes),
        }
        return {
            "schema_version": self.schema_version,
            "capsule_id": self.capsule_id,
            "publisher_id": self.publisher_id,
            "created_utc": self.created_utc,
            "expiry_utc": self.expiry_utc,
            "min_fractalpus_version": self.min_fractalpus_version,
            "parent_capsule_ids": list(self.parent_capsule_ids),
            "primitives": [primitive_record],
            "proof_certificate": cert,
            "leakage_attestation_digest": self.leakage_attestation_digest,
            "signature": (
                copy.deepcopy(self.signature) if self.signature is not None else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SignedTabletCapsule:
        """Strictly parse and validate a signed tablet capsule mapping."""
        if not isinstance(data, Mapping):
            raise TabletSchemaError("Capsule data must be a mapping")
        missing = sorted(k for k in _REQUIRED_CAPSULE_KEYS if k not in data)
        if missing:
            raise TabletSchemaError(
                f"Missing required capsule keys: {', '.join(missing)}"
            )

        schema_version = _require_non_empty_str(
            data.get("schema_version"), "schema_version"
        )
        capsule_kind = data.get("capsule_kind")
        if capsule_kind != CAPSULE_KIND:
            raise TabletSchemaError(f"capsule_kind must equal {CAPSULE_KIND!r}")
        signature_scheme = data.get("signature_scheme")
        if (
            not isinstance(signature_scheme, str)
            or signature_scheme not in SIGNATURE_SCHEMES
        ):
            raise TabletSchemaError(
                f"signature_scheme must be one of {SIGNATURE_SCHEMES}"
            )

        capsule_id = _require_sha256_id(data.get("capsule_id"), "capsule_id")
        tablet_id = _require_sha256_id(data.get("tablet_id"), "tablet_id")
        domain_pack = data.get("domain_pack")
        if not isinstance(domain_pack, str) or domain_pack not in DOMAIN_PACK_KINDS:
            raise TabletSchemaError(
                f"domain_pack must be one of {DOMAIN_PACK_KINDS}"
            )
        publisher_id = _require_non_empty_str(data.get("publisher_id"), "publisher_id")

        created_utc = data.get("created_utc")
        expiry_utc = data.get("expiry_utc")
        created_dt = parse_iso_utc(created_utc, "created_utc")
        expiry_dt = parse_iso_utc(expiry_utc, "expiry_utc")
        if expiry_dt <= created_dt:
            raise TabletSchemaError("expiry_utc must be strictly after created_utc")

        min_version = _require_non_empty_str(
            data.get("min_fractalpus_version"), "min_fractalpus_version"
        )
        raw_parents = _require_str_tuple(
            data.get("parent_capsule_ids"), "parent_capsule_ids", allow_empty=True
        )
        parent_ids = tuple(
            _require_sha256_id(pid, f"parent_capsule_ids[{idx}]")
            for idx, pid in enumerate(raw_parents)
        )
        tablet = _validate_mapping_copy(data.get("tablet"), "tablet")
        proof_certificate = _validate_mapping_copy(
            data.get("proof_certificate"), "proof_certificate"
        )
        leakage_digest = _require_non_empty_str(
            data.get("leakage_attestation_digest"), "leakage_attestation_digest"
        )

        raw_sig = data.get("signature")
        signature = (
            _validate_signature_dict(raw_sig, signature_scheme)
            if raw_sig is not None
            else None
        )

        return cls(
            schema_version=schema_version,
            capsule_kind=capsule_kind,
            capsule_id=capsule_id,
            tablet_id=tablet_id,
            domain_pack=domain_pack,
            publisher_id=publisher_id,
            created_utc=created_utc,
            expiry_utc=expiry_utc,
            min_fractalpus_version=min_version,
            parent_capsule_ids=parent_ids,
            tablet=tablet,
            proof_certificate=proof_certificate,
            leakage_attestation_digest=leakage_digest,
            signature_scheme=signature_scheme,
            signature=signature,
        )


@dataclass(frozen=True)
class TabletExportReceipt:
    """Structured receipt emitted by tablet federation export operations."""

    status: str
    reason: str
    tablet_id: str | None = None
    capsule_id: str | None = None
    domain_pack: str | None = None
    consent_state: str = "unasked"
    export_path: str | None = None
    bytes_written: int = 0
    violations: tuple[str, ...] = ()
    provenance: str = "live_execution"
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this export receipt to a JSON-compatible dict."""
        return {
            "status": self.status,
            "reason": self.reason,
            "tablet_id": self.tablet_id,
            "capsule_id": self.capsule_id,
            "domain_pack": self.domain_pack,
            "consent_state": self.consent_state,
            "export_path": self.export_path,
            "bytes_written": int(self.bytes_written),
            "violations": list(self.violations),
            "provenance": self.provenance,
            "latency_ms": float(self.latency_ms),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TabletExportReceipt:
        """Parse and validate a ``TabletExportReceipt`` from a mapping."""
        if not isinstance(data, Mapping):
            raise TabletSchemaError("Export receipt data must be a mapping")
        status = _require_non_empty_str(data.get("status"), "status")
        reason = _require_non_empty_str(data.get("reason"), "reason")
        provenance = data.get("provenance", "live_execution")
        if not isinstance(provenance, str) or provenance not in CANONICAL_PROVENANCES:
            raise TabletSchemaError(
                f"provenance must be one of {sorted(CANONICAL_PROVENANCES)}"
            )
        bytes_written = data.get("bytes_written", 0)
        if isinstance(bytes_written, bool) or not isinstance(bytes_written, int) or bytes_written < 0:
            raise TabletSchemaError("bytes_written must be a non-negative integer")
        latency_ms = data.get("latency_ms", 0.0)
        if isinstance(latency_ms, bool) or not isinstance(latency_ms, (int, float)):
            raise TabletSchemaError("latency_ms must be numeric")
        raw_violations = data.get("violations", ())
        violations = _require_str_tuple(raw_violations, "violations", allow_empty=True)
        return cls(
            status=status,
            reason=reason,
            tablet_id=_require_optional_str(data.get("tablet_id"), "tablet_id"),
            capsule_id=_require_optional_str(data.get("capsule_id"), "capsule_id"),
            domain_pack=_require_optional_str(data.get("domain_pack"), "domain_pack"),
            consent_state=_require_non_empty_str(
                data.get("consent_state", "unasked"), "consent_state"
            ),
            export_path=_require_optional_str(data.get("export_path"), "export_path"),
            bytes_written=bytes_written,
            violations=violations,
            provenance=provenance,
            latency_ms=float(latency_ms),
        )


@dataclass(frozen=True)
class TabletImportReceipt:
    """Structured receipt emitted by tablet federation import operations."""

    status: str
    reason: str
    consent_state: str = "unasked"
    capsules: tuple[dict[str, Any], ...] = ()
    tablets: tuple[dict[str, Any], ...] = ()
    rejected: tuple[dict[str, Any], ...] = ()
    bytes_read: int = 0
    provenance: str = "live_execution"
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this import receipt to a JSON-compatible dict."""
        return {
            "status": self.status,
            "reason": self.reason,
            "consent_state": self.consent_state,
            "capsules": [copy.deepcopy(c) for c in self.capsules],
            "tablets": [copy.deepcopy(t) for t in self.tablets],
            "rejected": [copy.deepcopy(r) for r in self.rejected],
            "bytes_read": int(self.bytes_read),
            "provenance": self.provenance,
            "latency_ms": float(self.latency_ms),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TabletImportReceipt:
        """Parse and validate a ``TabletImportReceipt`` from a mapping."""
        if not isinstance(data, Mapping):
            raise TabletSchemaError("Import receipt data must be a mapping")
        status = _require_non_empty_str(data.get("status"), "status")
        reason = _require_non_empty_str(data.get("reason"), "reason")
        provenance = data.get("provenance", "live_execution")
        if not isinstance(provenance, str) or provenance not in CANONICAL_PROVENANCES:
            raise TabletSchemaError(
                f"provenance must be one of {sorted(CANONICAL_PROVENANCES)}"
            )
        bytes_read = data.get("bytes_read", 0)
        if isinstance(bytes_read, bool) or not isinstance(bytes_read, int) or bytes_read < 0:
            raise TabletSchemaError("bytes_read must be a non-negative integer")
        latency_ms = data.get("latency_ms", 0.0)
        if isinstance(latency_ms, bool) or not isinstance(latency_ms, (int, float)):
            raise TabletSchemaError("latency_ms must be numeric")

        def _mapping_tuple(field_name: str) -> tuple[dict[str, Any], ...]:
            raw = data.get(field_name, ())
            if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
                raise TabletSchemaError(f"{field_name} must be a sequence of mappings")
            return tuple(
                _validate_mapping_copy(item, f"{field_name}[{idx}]")
                for idx, item in enumerate(raw)
            )

        return cls(
            status=status,
            reason=reason,
            consent_state=_require_non_empty_str(
                data.get("consent_state", "unasked"), "consent_state"
            ),
            capsules=_mapping_tuple("capsules"),
            tablets=_mapping_tuple("tablets"),
            rejected=_mapping_tuple("rejected"),
            bytes_read=bytes_read,
            provenance=provenance,
            latency_ms=float(latency_ms),
        )
