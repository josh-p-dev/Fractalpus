"""Federated knowledge tablets, graveyard scars, and eval receipts.

Pure Python 3.10+ standard-library implementation providing:
- Canonical JSON serialization and SHA-256 content-addressed bundle IDs.
- Fail-closed public-hygiene scanning for secrets, local paths, private IPs,
  and caller-supplied forbidden substrings.
- Detached HMAC-SHA256 publisher keyring signing and verification.
- Zero-trust local re-verification registry with expiry, deduplication,
  supersession cycle detection, and deterministic directory sync.
- Atomic JSON / append-only JSONL export transport.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import inspect
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
ARTIFACT_TYPES: tuple[str, ...] = ("knowledge_tablet", "graveyard_scar", "eval_receipt")
TRUST_TIERS: tuple[str, ...] = (
    "locally_verified",
    "rejected_local_check",
    "quarantined",
    "superseded",
    "expired",
)
EVAL_OUTCOMES: tuple[str, ...] = ("pass", "fail", "inconclusive", "negative")

__all__ = [
    "ARTIFACT_TYPES",
    "AirgapExportBlockedError",
    "BundleRecord",
    "DownstreamActivationReceipt",
    "EVAL_OUTCOMES",
    "FederatedBundle",
    "FederatedRegistry",
    "HygieneViolation",
    "HygieneViolationError",
    "IntegrityError",
    "PruneReport",
    "PublisherKeyring",
    "SCHEMA_VERSION",
    "SyncReport",
    "TRUST_TIERS",
    "VerificationResult",
    "assert_tablet_export_allowed",
    "canonical_json_bytes",
    "compute_bundle_id",
    "export_bundle",
    "export_proof_capsule",
    "export_web_asset_contract_capsule",
    "import_proof_capsule",
    "main",
    "run_web_asset_contract_capsule",
    "scan_bundle_hygiene",
    "verify_bundle_integrity",
    "verify_bundle_merkle_inclusion",
    "verify_downstream_activation_gate",
    "verify_proof_capsule",
    "verify_web_asset_contract_capsule",
]

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_BUNDLE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ISO_UTC_RE = re.compile(
    r"^(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})T"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?:\.(?P<frac>\d{1,6}))?Z$"
)

_REQUIRED_BUNDLE_KEYS: frozenset[str] = frozenset({
    "schema_version",
    "artifact_type",
    "publisher_id",
    "created_utc",
    "reason",
    "expiry_utc",
    "scope_tags",
    "payload",
    "bundle_id",
})

_PLACEHOLDER_USERS: frozenset[str] = frozenset({
    "user",
    "username",
    "name",
    "you",
    "your-user",
    "your_user",
    "yourname",
    "runner",
    "runneradmin",
})

_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset({
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "access_token",
    "auth_token",
    "private_key",
    "client_secret",
})

# Dynamic regex construction avoids embedding literal secret prefixes or sample tokens.
_SECRET_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "github_token",
        re.compile(
            r"\b(?:"
            + "gh" + "p_"
            + "|" + "gh" + "o_"
            + "|" + "gh" + "u_"
            + "|" + "gh" + "s_"
            + "|" + "gh" + "r_"
            + r")[A-Za-z0-9]{20,}\b"
        ),
        "Possible GitHub token detected.",
    ),
    (
        "github_fine_grained_token",
        re.compile(r"\b" + "git" + "hub_pat_" + r"[A-Za-z0-9_]{22,}\b"),
        "Possible GitHub fine-grained token detected.",
    ),
    (
        "openai_style_key",
        re.compile(r"\b" + "sk" + r"-" + r"(?:proj-)?" + r"[A-Za-z0-9_-]{20,}\b"),
        "Possible API key detected.",
    ),
    (
        "aws_access_key",
        re.compile(r"\b" + "AK" + "IA" + r"[0-9A-Z]{16}\b"),
        "Possible cloud access key detected.",
    ),
    (
        "private_key_header",
        re.compile(
            "-----" + "BEGIN "
            + r"(?:(?:RSA|EC|DSA|OPENSSH|ENCRYPTED|PGP) )?"
            + "PRIVATE " + "KEY" + "-----"
        ),
        "PEM private key header detected.",
    ),
    (
        "bearer_token",
        re.compile(r"\b" + "Bea" + "rer" + r"\s+\S{12,}", re.IGNORECASE),
        "Possible bearer credential detected.",
    ),
    (
        "slack_token",
        re.compile(r"\b" + "xo" + "x" + r"[baprs]-[A-Za-z0-9-]{10,}\b"),
        "Possible Slack token detected.",
    ),
    (
        "gitlab_token",
        re.compile(r"\b" + "gl" + "pat-" + r"[A-Za-z0-9_-]{20,}\b"),
        "Possible GitLab token detected.",
    ),
    (
        "google_api_key",
        re.compile(r"\b" + "AI" + "zaSy" + r"[A-Za-z0-9_-]{30,}\b"),
        "Possible Google API key detected.",
    ),
    (
        "huggingface_token",
        re.compile(r"\b" + "hf" + "_" + r"[A-Za-z0-9]{20,}\b"),
        "Possible HuggingFace token detected.",
    ),
    (
        "credential_assignment",
        re.compile(
            r"\b(?:password|passwd|api_key|apikey|secret|access_token|auth_token|client_secret|token)"
            r"\s*[:=]\s*['\"]?[^\s'\",;]{4,}",
            re.IGNORECASE,
        ),
        "Possible inline credential assignment detected.",
    ),
)

_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\|/)")
_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9._-]+\\[A-Za-z0-9.$_-]+")
_MACOS_USER_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/Users/([A-Za-z0-9._<>-]+)")
_LINUX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/home/([A-Za-z0-9._<>-]+)")

_RFC1918_IP_RE = re.compile(
    r"(?<![0-9.])("
    + "10" + r"\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    + "|" + "192" + r"\." + "168" + r"\.\d{1,3}\.\d{1,3}"
    + "|" + "172" + r"\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    + r")(?![0-9.])"
)

# Hard Privacy Rail regexes assembled dynamically to keep public hygiene clean.
_GH_CAPTURE_RE = re.compile(
    r"\." + "ghost_hands" + "-" + "capture" + r"\.[A-Za-z0-9]{1,10}\b",
    re.IGNORECASE,
)
_OPS_CAPTURES_PATH_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])\.o" + "ps" + r"[\\/]+" + "cap" + "tures" + r"(?:[\\/]|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HygieneViolation:
    """Single redaction/hygiene finding without raw secret material."""

    code: str
    field_path: str
    detail: str


class HygieneViolationError(ValueError):
    """Raised when a bundle or payload fails the fail-closed hygiene gate."""

    def __init__(
        self,
        violations: Sequence[HygieneViolation],
        message: str | None = None,
    ) -> None:
        self.violations: tuple[HygieneViolation, ...] = tuple(violations)
        if message is None:
            summary = ", ".join(f"{v.code}@{v.field_path}" for v in self.violations)
            message = f"Hygiene violations detected: {summary}" if summary else "Hygiene violations detected"
        super().__init__(message)


class IntegrityError(ValueError):
    """Raised when bundle schema, timestamp, content hash, or signature validation fails."""


@dataclass
class VerificationResult:
    """Outcome returned by a local verifier callback."""

    passed: bool
    witness: dict[str, Any]
    duration_ms: float = 0.0


@dataclass
class BundleRecord:
    """Registry entry tracking trust tier, admission timestamp, and witness."""

    bundle: FederatedBundle
    trust_tier: str
    admitted_utc: str
    verification_witness: dict[str, Any]
    superseded_by: str | None = None


@dataclass
class SyncReport:
    """Structured summary of a directory sync run."""

    admitted: list[str] = field(default_factory=list)
    rejected_local_check: list[str] = field(default_factory=list)
    rejected_hygiene: list[dict[str, Any]] = field(default_factory=list)
    rejected_integrity: list[dict[str, Any]] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    superseded: list[str] = field(default_factory=list)


@dataclass
class PruneReport:
    """Summary returned by ``FederatedRegistry.prune``."""

    expired_ids: list[str]
    superseded_ids: list[str]
    active_remaining: int


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize ``obj`` as deterministic UTF-8 canonical JSON bytes."""
    try:
        encoded = json.dumps(
            obj,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise IntegrityError(f"Value is not canonical JSON serializable: {exc}") from exc
    return encoded.encode("utf-8")


def compute_bundle_id(unsigned_body: Mapping[str, Any]) -> str:
    """Compute the SHA-256 content-addressed bundle identifier."""
    if not isinstance(unsigned_body, Mapping):
        raise IntegrityError("unsigned_body must be a mapping")
    digest = hashlib.sha256(canonical_json_bytes(dict(unsigned_body))).hexdigest()
    return f"sha256:{digest}"


def _utc_now_iso() -> str:
    """Return current UTC timestamp formatted as YYYY-MM-DDTHH:MM:SSZ."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(value: Any, field_name: str) -> datetime:
    """Parse a strict ISO-8601 UTC timestamp ending in ``Z``."""
    if not isinstance(value, str) or not value:
        raise IntegrityError(f"{field_name} must be a non-empty ISO-8601 UTC string ending in 'Z'")
    match = _ISO_UTC_RE.match(value)
    if not match:
        raise IntegrityError(f"{field_name} must be a strict ISO-8601 UTC timestamp ending in 'Z'")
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
        raise IntegrityError(f"{field_name} is not a valid calendar UTC timestamp: {exc}") from exc


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntegrityError(f"{field_name} must be a non-empty string")
    return value


def _require_str_list(value: Any, field_name: str, *, allow_empty: bool) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise IntegrityError(f"{field_name} must be a list of non-empty strings")
    if not allow_empty and len(value) == 0:
        raise IntegrityError(f"{field_name} must be a non-empty list of non-empty strings")
    result: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise IntegrityError(f"{field_name}[{idx}] must be a non-empty string")
        result.append(item)
    return result


def _validate_signature_shape(signature: Any) -> dict[str, Any]:
    if not isinstance(signature, Mapping):
        raise IntegrityError("signature must be a mapping")
    alg = signature.get("algorithm")
    key_id = signature.get("key_id")
    digest = signature.get("digest")
    if alg != "hmac-sha256":
        raise IntegrityError("signature.algorithm must be 'hmac-sha256'")
    if not isinstance(key_id, str) or not key_id.strip():
        raise IntegrityError("signature.key_id must be a non-empty string")
    if not isinstance(digest, str) or not _HEX64_RE.match(digest):
        raise IntegrityError("signature.digest must be a 64-char lowercase hex string")
    return {"algorithm": "hmac-sha256", "key_id": key_id, "digest": digest}


def _validate_payload(artifact_type: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise IntegrityError("payload must be a mapping")
    copied = copy.deepcopy(dict(payload))
    canonical_json_bytes(copied)  # Reject NaN/Inf and non-JSON-serializable values.

    if artifact_type == "knowledge_tablet":
        _require_non_empty_str(copied.get("rule_id"), "payload.rule_id")
        _require_non_empty_str(copied.get("statement"), "payload.statement")
        _require_non_empty_str(copied.get("mechanism"), "payload.mechanism")
        counterexamples = copied.get("counterexamples")
        if not isinstance(counterexamples, list):
            raise IntegrityError("payload.counterexamples must be a list")
        verifier_suite = copied.get("verifier_suite")
        if not isinstance(verifier_suite, list) or len(verifier_suite) == 0:
            raise IntegrityError("payload.verifier_suite must be a non-empty list of dicts")
        for idx, entry in enumerate(verifier_suite):
            if not isinstance(entry, dict):
                raise IntegrityError(f"payload.verifier_suite[{idx}] must be a dict")
        _require_str_list(copied.get("domain_tags"), "payload.domain_tags", allow_empty=False)
    elif artifact_type == "graveyard_scar":
        _require_non_empty_str(copied.get("scar_id"), "payload.scar_id")
        _require_non_empty_str(copied.get("hypothesis"), "payload.hypothesis")
        _require_non_empty_str(copied.get("failure_mode"), "payload.failure_mode")
        failing_witness = copied.get("failing_witness")
        if not isinstance(failing_witness, dict) or len(failing_witness) == 0:
            raise IntegrityError("payload.failing_witness must be a non-empty dict")
        _require_str_list(copied.get("domain_tags"), "payload.domain_tags", allow_empty=False)
    elif artifact_type == "eval_receipt":
        _require_non_empty_str(copied.get("benchmark_id"), "payload.benchmark_id")
        manifest_sha = copied.get("manifest_sha256")
        if not isinstance(manifest_sha, str) or not _HEX64_RE.match(manifest_sha):
            raise IntegrityError("payload.manifest_sha256 must be a 64-char lowercase hex SHA-256")
        outcome = copied.get("outcome")
        if not isinstance(outcome, str) or outcome not in EVAL_OUTCOMES:
            raise IntegrityError(f"payload.outcome must be one of {EVAL_OUTCOMES}")
        metrics = copied.get("metrics")
        if not isinstance(metrics, dict):
            raise IntegrityError("payload.metrics must be a dict")
        _require_str_list(copied.get("domain_tags"), "payload.domain_tags", allow_empty=False)
    else:
        raise IntegrityError(f"artifact_type must be one of {ARTIFACT_TYPES}")

    return copied


def _validate_bundle_fields(
    *,
    schema_version: Any,
    artifact_type: Any,
    publisher_id: Any,
    created_utc: Any,
    reason: Any,
    expiry_utc: Any,
    scope_tags: Any,
    payload: Any,
    supersedes_bundle_id: Any,
    remote_claims: Any,
    bundle_id: Any | None = None,
    signature: Any | None = None,
    require_bundle_id: bool = True,
) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
    if schema_version != SCHEMA_VERSION:
        raise IntegrityError(f"schema_version must equal {SCHEMA_VERSION!r}")
    if not isinstance(artifact_type, str) or artifact_type not in ARTIFACT_TYPES:
        raise IntegrityError(f"artifact_type must be one of {ARTIFACT_TYPES}")
    pub_id = _require_non_empty_str(publisher_id, "publisher_id")
    rsn = _require_non_empty_str(reason, "reason")

    created_dt = _parse_iso_utc(created_utc, "created_utc")
    expiry_dt = _parse_iso_utc(expiry_utc, "expiry_utc")
    if expiry_dt <= created_dt:
        raise IntegrityError("expiry_utc must be strictly after created_utc")

    tags_list = _require_str_list(scope_tags, "scope_tags", allow_empty=True)
    clean_payload = _validate_payload(artifact_type, payload)

    if supersedes_bundle_id is not None:
        if not isinstance(supersedes_bundle_id, str) or not _BUNDLE_ID_RE.match(supersedes_bundle_id):
            raise IntegrityError("supersedes_bundle_id must match 'sha256:<64-hex>'")

    if remote_claims is None:
        clean_remote_claims: dict[str, Any] = {}
    elif isinstance(remote_claims, Mapping):
        clean_remote_claims = copy.deepcopy(dict(remote_claims))
        canonical_json_bytes(clean_remote_claims)
    else:
        raise IntegrityError("remote_claims must be a mapping")

    validated_bundle_id = ""
    if require_bundle_id:
        if not isinstance(bundle_id, str) or not _BUNDLE_ID_RE.match(bundle_id):
            raise IntegrityError("bundle_id must match 'sha256:<64-hex>'")
        validated_bundle_id = bundle_id

    validated_sig: dict[str, Any] | None = None
    if signature is not None:
        validated_sig = _validate_signature_shape(signature)

    normalized: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "artifact_type": artifact_type,
        "publisher_id": pub_id,
        "created_utc": created_utc,
        "reason": rsn,
        "expiry_utc": expiry_utc,
        "scope_tags": tags_list,
        "payload": clean_payload,
        "supersedes_bundle_id": supersedes_bundle_id,
        "remote_claims": clean_remote_claims,
    }
    return normalized, validated_bundle_id, validated_sig


@dataclass
class FederatedBundle:
    """Content-addressed federated artifact envelope."""

    schema_version: str
    artifact_type: str
    publisher_id: str
    created_utc: str
    reason: str
    expiry_utc: str
    scope_tags: tuple[str, ...]
    payload: dict[str, Any]
    supersedes_bundle_id: str | None = None
    remote_claims: dict[str, Any] = field(default_factory=dict)
    bundle_id: str = ""
    signature: dict[str, Any] | None = None

    def unsigned_body(self) -> dict[str, Any]:
        """Return a deep-copied unsigned body dict excluding bundle_id and signature."""
        return {
            "schema_version": self.schema_version,
            "artifact_type": self.artifact_type,
            "publisher_id": self.publisher_id,
            "created_utc": self.created_utc,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "scope_tags": list(self.scope_tags),
            "payload": copy.deepcopy(self.payload),
            "supersedes_bundle_id": self.supersedes_bundle_id,
            "remote_claims": copy.deepcopy(self.remote_claims),
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full bundle including bundle_id and signature."""
        data = self.unsigned_body()
        data["bundle_id"] = self.bundle_id
        data["signature"] = copy.deepcopy(self.signature) if self.signature is not None else None
        return data

    def to_canonical_json(self) -> str:
        """Serialize the full bundle as canonical UTF-8 JSON text."""
        return canonical_json_bytes(self.to_dict()).decode("utf-8")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FederatedBundle:
        """Strictly parse and validate a bundle mapping."""
        if not isinstance(data, Mapping):
            raise IntegrityError("Bundle data must be a mapping")
        missing = sorted(k for k in _REQUIRED_BUNDLE_KEYS if k not in data)
        if missing:
            raise IntegrityError(f"Missing required bundle keys: {', '.join(missing)}")

        normalized, bundle_id, sig = _validate_bundle_fields(
            schema_version=data.get("schema_version"),
            artifact_type=data.get("artifact_type"),
            publisher_id=data.get("publisher_id"),
            created_utc=data.get("created_utc"),
            reason=data.get("reason"),
            expiry_utc=data.get("expiry_utc"),
            scope_tags=data.get("scope_tags"),
            payload=data.get("payload"),
            supersedes_bundle_id=data.get("supersedes_bundle_id"),
            remote_claims=data.get("remote_claims", {}),
            bundle_id=data.get("bundle_id"),
            signature=data.get("signature"),
            require_bundle_id=True,
        )
        return cls(
            schema_version=normalized["schema_version"],
            artifact_type=normalized["artifact_type"],
            publisher_id=normalized["publisher_id"],
            created_utc=normalized["created_utc"],
            reason=normalized["reason"],
            expiry_utc=normalized["expiry_utc"],
            scope_tags=tuple(normalized["scope_tags"]),
            payload=normalized["payload"],
            supersedes_bundle_id=normalized["supersedes_bundle_id"],
            remote_claims=normalized["remote_claims"],
            bundle_id=bundle_id,
            signature=sig,
        )

    @classmethod
    def create(
        cls,
        *,
        artifact_type: str,
        publisher_id: str,
        reason: str,
        expiry_utc: str,
        payload: Mapping[str, Any],
        scope_tags: Sequence[str] = (),
        created_utc: str | None = None,
        supersedes_bundle_id: str | None = None,
        remote_claims: Mapping[str, Any] | None = None,
        schema_version: str = SCHEMA_VERSION,
    ) -> FederatedBundle:
        """Create and content-address a new validated ``FederatedBundle``."""
        ts = _utc_now_iso() if created_utc is None else created_utc
        normalized, _, _ = _validate_bundle_fields(
            schema_version=schema_version,
            artifact_type=artifact_type,
            publisher_id=publisher_id,
            created_utc=ts,
            reason=reason,
            expiry_utc=expiry_utc,
            scope_tags=list(scope_tags),
            payload=payload,
            supersedes_bundle_id=supersedes_bundle_id,
            remote_claims=remote_claims if remote_claims is not None else {},
            require_bundle_id=False,
        )
        bundle_id = compute_bundle_id(normalized)
        return cls(
            schema_version=normalized["schema_version"],
            artifact_type=normalized["artifact_type"],
            publisher_id=normalized["publisher_id"],
            created_utc=normalized["created_utc"],
            reason=normalized["reason"],
            expiry_utc=normalized["expiry_utc"],
            scope_tags=tuple(normalized["scope_tags"]),
            payload=normalized["payload"],
            supersedes_bundle_id=normalized["supersedes_bundle_id"],
            remote_claims=normalized["remote_claims"],
            bundle_id=bundle_id,
            signature=None,
        )


def _is_placeholder_user(username: str) -> bool:
    if username.startswith("<") and username.endswith(">") and len(username) > 2:
        return True
    return username.strip("<>").lower() in _PLACEHOLDER_USERS


def _is_valid_ipv4_octets(ip_text: str) -> bool:
    parts = ip_text.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        try:
            octet = int(part)
        except ValueError:
            return False
        if not (0 <= octet <= 255):
            return False
    return True


def _scan_text(
    text: str,
    field_path: str,
    compiled_custom: list[re.Pattern[str]],
    violations: list[HygieneViolation],
) -> None:
    for code, pattern, detail in _SECRET_VALUE_PATTERNS:
        if pattern.search(text):
            violations.append(HygieneViolation(code=code, field_path=field_path, detail=detail))

    if _WINDOWS_DRIVE_PATH_RE.search(text):
        violations.append(
            HygieneViolation(
                code="windows_local_path",
                field_path=field_path,
                detail="Machine-local Windows drive path detected.",
            )
        )

    if _UNC_PATH_RE.search(text):
        violations.append(
            HygieneViolation(
                code="unc_local_path",
                field_path=field_path,
                detail="Machine-local UNC network path detected.",
            )
        )

    for match in _MACOS_USER_PATH_RE.finditer(text):
        user_part = match.group(1).rstrip(".,;:!?)")
        if not _is_placeholder_user(user_part):
            violations.append(
                HygieneViolation(
                    code="macos_user_path",
                    field_path=field_path,
                    detail="Machine-local macOS user path detected.",
                )
            )
            break

    for match in _LINUX_HOME_PATH_RE.finditer(text):
        user_part = match.group(1).rstrip(".,;:!?)")
        if not _is_placeholder_user(user_part):
            violations.append(
                HygieneViolation(
                    code="linux_home_path",
                    field_path=field_path,
                    detail="Machine-local Linux home path detected.",
                )
            )
            break

    for match in _RFC1918_IP_RE.finditer(text):
        if _is_valid_ipv4_octets(match.group(1)):
            violations.append(
                HygieneViolation(
                    code="rfc1918_ip",
                    field_path=field_path,
                    detail="Private RFC1918 IPv4 address detected.",
                )
            )
            break

    if _GH_CAPTURE_RE.search(text):
        violations.append(
            HygieneViolation(
                code="hard_privacy_rail_capture_file",
                field_path=field_path,
                detail="Hard Privacy Rail capture filename detected.",
            )
        )

    if _OPS_CAPTURES_PATH_RE.search(text):
        violations.append(
            HygieneViolation(
                code="hard_privacy_rail_captures_path",
                field_path=field_path,
                detail="Hard Privacy Rail local captures directory path detected.",
            )
        )

    for idx, pattern in enumerate(compiled_custom):
        if pattern.search(text):
            violations.append(
                HygieneViolation(
                    code="forbidden_pattern",
                    field_path=field_path,
                    detail=f"Matched caller-supplied forbidden pattern #{idx + 1}.",
                )
            )


def _scan_recursive(
    obj: Any,
    field_path: str,
    compiled_custom: list[re.Pattern[str]],
    violations: list[HygieneViolation],
) -> None:
    if isinstance(obj, str):
        _scan_text(obj, field_path, compiled_custom, violations)
    elif isinstance(obj, Mapping):
        for key, value in obj.items():
            key_str = key if isinstance(key, str) else str(key)
            child_path = f"{field_path}.{key_str}"
            if isinstance(key, str):
                _scan_text(key, child_path, compiled_custom, violations)
                if key.lower() in _SENSITIVE_KEY_NAMES and isinstance(value, str) and value.strip():
                    violations.append(
                        HygieneViolation(
                            code="sensitive_key_value",
                            field_path=child_path,
                            detail="Sensitive credential field contains a non-empty string value.",
                        )
                    )
            _scan_recursive(value, child_path, compiled_custom, violations)
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _scan_recursive(item, f"{field_path}[{idx}]", compiled_custom, violations)


def scan_bundle_hygiene(
    obj: Any,
    *,
    forbidden_patterns: Sequence[str] = (),
) -> list[HygieneViolation]:
    """Recursively scan a bundle, mapping, sequence, or string for hygiene leaks."""
    target = obj.to_dict() if isinstance(obj, FederatedBundle) else obj
    compiled_custom = [
        re.compile(re.escape(pat), re.IGNORECASE)
        for pat in forbidden_patterns
        if isinstance(pat, str) and pat
    ]
    violations: list[HygieneViolation] = []
    _scan_recursive(target, "$", compiled_custom, violations)
    return violations


def _signature_message_bytes(bundle: FederatedBundle) -> bytes:
    return canonical_json_bytes({
        "bundle_id": bundle.bundle_id,
        "unsigned_body": bundle.unsigned_body(),
    })


class PublisherKeyring:
    """HMAC-SHA256 keyring for detached bundle signing and verification."""

    def __init__(self, keys: Mapping[str, bytes] | None = None) -> None:
        self._keys: dict[str, bytes] = {}
        if keys is not None:
            for key_id, secret in keys.items():
                self.add_key(key_id, secret)

    def add_key(self, key_id: str, secret: bytes) -> None:
        """Register a publisher signing key."""
        if not isinstance(key_id, str) or not key_id.strip():
            raise IntegrityError("key_id must be a non-empty string")
        if not isinstance(secret, (bytes, bytearray)) or len(secret) == 0:
            raise IntegrityError("secret must be non-empty bytes")
        self._keys[key_id] = bytes(secret)

    def sign_bundle(self, bundle: FederatedBundle, key_id: str) -> FederatedBundle:
        """Return a new bundle signed with the specified keyring key."""
        if not isinstance(bundle, FederatedBundle):
            raise IntegrityError("bundle must be a FederatedBundle")
        if key_id not in self._keys:
            raise IntegrityError(f"Unknown signing key_id: {key_id!r}")
        verify_bundle_integrity(bundle, keyring=None, require_signature=False)
        digest = hmac.new(
            self._keys[key_id],
            _signature_message_bytes(bundle),
            hashlib.sha256,
        ).hexdigest()
        return FederatedBundle(
            schema_version=bundle.schema_version,
            artifact_type=bundle.artifact_type,
            publisher_id=bundle.publisher_id,
            created_utc=bundle.created_utc,
            reason=bundle.reason,
            expiry_utc=bundle.expiry_utc,
            scope_tags=tuple(bundle.scope_tags),
            payload=copy.deepcopy(bundle.payload),
            supersedes_bundle_id=bundle.supersedes_bundle_id,
            remote_claims=copy.deepcopy(bundle.remote_claims),
            bundle_id=bundle.bundle_id,
            signature={"algorithm": "hmac-sha256", "key_id": key_id, "digest": digest},
        )

    def verify_signature(self, bundle: FederatedBundle) -> bool:
        """Verify ``bundle.signature`` in constant time; return False on any mismatch."""
        if not isinstance(bundle, FederatedBundle) or bundle.signature is None:
            return False
        try:
            sig = _validate_signature_shape(bundle.signature)
        except IntegrityError:
            return False
        secret = self._keys.get(sig["key_id"])
        if secret is None:
            return False
        try:
            message = _signature_message_bytes(bundle)
        except IntegrityError:
            return False
        expected = hmac.new(secret, message, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig["digest"])


def verify_bundle_integrity(
    bundle: FederatedBundle,
    *,
    keyring: PublisherKeyring | None = None,
    require_signature: bool = False,
) -> None:
    """Validate bundle schema, content-addressed ID, and optional/required signature."""
    if not isinstance(bundle, FederatedBundle):
        raise IntegrityError("bundle must be a FederatedBundle")

    normalized, validated_bundle_id, validated_sig = _validate_bundle_fields(
        schema_version=bundle.schema_version,
        artifact_type=bundle.artifact_type,
        publisher_id=bundle.publisher_id,
        created_utc=bundle.created_utc,
        reason=bundle.reason,
        expiry_utc=bundle.expiry_utc,
        scope_tags=bundle.scope_tags,
        payload=bundle.payload,
        supersedes_bundle_id=bundle.supersedes_bundle_id,
        remote_claims=bundle.remote_claims,
        bundle_id=bundle.bundle_id,
        signature=bundle.signature,
        require_bundle_id=True,
    )
    expected_id = compute_bundle_id(normalized)
    if not hmac.compare_digest(expected_id, validated_bundle_id):
        raise IntegrityError("bundle_id mismatch: content hash does not match unsigned body")

    if require_signature:
        if validated_sig is None:
            raise IntegrityError("Signature is required but missing")
        if keyring is None:
            raise IntegrityError("Keyring is required to verify bundle signature")
        if not keyring.verify_signature(bundle):
            raise IntegrityError("Bundle signature verification failed")
    elif validated_sig is not None and keyring is not None:
        if not keyring.verify_signature(bundle):
            raise IntegrityError("Bundle signature verification failed")


def _load_source_data(
    source: FederatedBundle | Mapping[str, Any] | str | bytes | Path,
) -> tuple[dict[str, Any], FederatedBundle | None]:
    if isinstance(source, FederatedBundle):
        return source.to_dict(), source
    if isinstance(source, Mapping):
        return dict(source), None
    if isinstance(source, Path):
        if source.is_symlink():
            raise IntegrityError("Refusing to import symlink bundle file")
        try:
            raw_text = source.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise IntegrityError(f"Failed to read bundle file: {exc}") from exc
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise IntegrityError(f"Malformed JSON in bundle file: {exc}") from exc
        if not isinstance(parsed, dict):
            raise IntegrityError("Bundle JSON root must be an object")
        return parsed, None
    if isinstance(source, (bytes, bytearray)):
        try:
            raw_text = bytes(source).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IntegrityError(f"Invalid UTF-8 bundle bytes: {exc}") from exc
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise IntegrityError(f"Malformed JSON in bundle bytes: {exc}") from exc
        if not isinstance(parsed, dict):
            raise IntegrityError("Bundle JSON root must be an object")
        return parsed, None
    if isinstance(source, str):
        try:
            parsed = json.loads(source)
        except json.JSONDecodeError as exc:
            raise IntegrityError(f"Malformed JSON in bundle string: {exc}") from exc
        if not isinstance(parsed, dict):
            raise IntegrityError("Bundle JSON root must be an object")
        return parsed, None
    raise IntegrityError(f"Unsupported bundle source type: {type(source).__name__}")


def _run_verifier(
    verifier: Callable[[FederatedBundle], VerificationResult],
    bundle: FederatedBundle,
) -> tuple[str, dict[str, Any]]:
    started = time.perf_counter()
    try:
        result = verifier(bundle)
    except Exception as exc:  # fail-closed on verifier exceptions
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return (
            "rejected_local_check",
            {
                "error": f"verifier_exception:{type(exc).__name__}",
                "detail": str(exc)[:256],
                "duration_ms": elapsed_ms,
                "passed": False,
            },
        )
    elapsed_ms = result.duration_ms if result.duration_ms else (time.perf_counter() - started) * 1000.0
    witness = copy.deepcopy(result.witness) if isinstance(result.witness, dict) else {"raw": str(result.witness)}
    witness["duration_ms"] = elapsed_ms
    witness["passed"] = bool(result.passed)
    tier = "locally_verified" if result.passed else "rejected_local_check"
    return tier, witness


class FederatedRegistry:
    """Zero-trust local admissions registry for federated artifacts."""

    def __init__(
        self,
        *,
        tablet_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
        scar_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
        keyring: PublisherKeyring | None = None,
        require_signature: bool = False,
        forbidden_patterns: Sequence[str] = (),
    ) -> None:
        self.tablet_verifier = tablet_verifier
        self.scar_verifier = scar_verifier
        self.keyring = keyring
        self.require_signature = require_signature
        self.forbidden_patterns: tuple[str, ...] = tuple(forbidden_patterns)
        self._records: dict[str, BundleRecord] = {}

    def _check_supersession_cycle(self, new_id: str, target_id: str) -> None:
        if target_id == new_id:
            raise IntegrityError("supersession_cycle_detected")
        visited: set[str] = {new_id}
        current: str | None = target_id
        while current is not None:
            if current in visited:
                raise IntegrityError("supersession_cycle_detected")
            visited.add(current)
            rec = self._records.get(current)
            if rec is None:
                break
            current = rec.bundle.supersedes_bundle_id

    def import_bundle(
        self,
        source: FederatedBundle | Mapping[str, Any] | str | bytes | Path,
        *,
        now_utc: str | None = None,
        tablet_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
        scar_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
    ) -> BundleRecord:
        """Scan, verify, deduplicate, check expiry/supersession, and admit a bundle."""
        raw_data, _ = _load_source_data(source)

        violations = scan_bundle_hygiene(raw_data, forbidden_patterns=self.forbidden_patterns)
        if violations:
            raise HygieneViolationError(violations)

        bundle = FederatedBundle.from_dict(raw_data)
        verify_bundle_integrity(
            bundle,
            keyring=self.keyring,
            require_signature=self.require_signature,
        )

        # Deduplication
        existing = self._records.get(bundle.bundle_id)
        if existing is not None:
            if canonical_json_bytes(existing.bundle.unsigned_body()) != canonical_json_bytes(bundle.unsigned_body()):
                raise IntegrityError("bundle_id collision with differing canonical unsigned body")
            return existing

        effective_now_iso = _utc_now_iso() if now_utc is None else now_utc
        now_dt = _parse_iso_utc(effective_now_iso, "now_utc")
        expiry_dt = _parse_iso_utc(bundle.expiry_utc, "expiry_utc")

        if expiry_dt <= now_dt:
            record = BundleRecord(
                bundle=bundle,
                trust_tier="expired",
                admitted_utc=effective_now_iso,
                verification_witness={"expired": True, "expiry_utc": bundle.expiry_utc},
            )
            self._records[bundle.bundle_id] = record
            return record

        if bundle.artifact_type == "knowledge_tablet":
            verifier = tablet_verifier if tablet_verifier is not None else self.tablet_verifier
            if verifier is None:
                tier = "rejected_local_check"
                witness: dict[str, Any] = {"error": "local_verifier_required", "passed": False}
            else:
                tier, witness = _run_verifier(verifier, bundle)
        elif bundle.artifact_type == "graveyard_scar":
            verifier = scar_verifier if scar_verifier is not None else self.scar_verifier
            if verifier is None:
                tier = "locally_verified"
                witness = {"passed": True, "failing_witness_present": True}
            else:
                tier, witness = _run_verifier(verifier, bundle)
        else:  # eval_receipt
            tier = "locally_verified"
            witness = {
                "passed": True,
                "outcome": bundle.payload["outcome"],
                "manifest_sha256": bundle.payload["manifest_sha256"],
            }

        # Check supersession cycle BEFORE mutating registry state.
        if tier == "locally_verified" and bundle.supersedes_bundle_id is not None:
            self._check_supersession_cycle(bundle.bundle_id, bundle.supersedes_bundle_id)

        record = BundleRecord(
            bundle=bundle,
            trust_tier=tier,
            admitted_utc=effective_now_iso,
            verification_witness=witness,
        )
        self._records[bundle.bundle_id] = record

        if tier == "locally_verified":
            # Forward direction: supersede an already-present target.
            if bundle.supersedes_bundle_id is not None:
                target = self._records.get(bundle.supersedes_bundle_id)
                if target is not None and target.trust_tier == "locally_verified":
                    target.trust_tier = "superseded"
                    target.superseded_by = bundle.bundle_id
            # Reverse direction: an already-present locally_verified record may supersede this arrival.
            for bid in sorted(self._records):
                if bid == bundle.bundle_id:
                    continue
                other = self._records[bid]
                if (
                    other.trust_tier == "locally_verified"
                    and other.bundle.supersedes_bundle_id == bundle.bundle_id
                ):
                    record.trust_tier = "superseded"
                    record.superseded_by = other.bundle.bundle_id
                    break

        return record

    def prune(self, *, now_utc: str | None = None) -> PruneReport:
        """Mark expired active records and return cumulative sorted inventory.

        ``expired_ids`` and ``superseded_ids`` report the cumulative sorted
        inventory of expired and superseded records in the registry alongside
        ``active_remaining``.
        """
        effective_now_iso = _utc_now_iso() if now_utc is None else now_utc
        now_dt = _parse_iso_utc(effective_now_iso, "now_utc")
        expired_ids: list[str] = []
        superseded_ids: list[str] = []
        active_remaining = 0

        for bundle_id, rec in self._records.items():
            if rec.trust_tier == "locally_verified":
                expiry_dt = _parse_iso_utc(rec.bundle.expiry_utc, "expiry_utc")
                if expiry_dt <= now_dt:
                    rec.trust_tier = "expired"
                    expired_ids.append(bundle_id)
                else:
                    active_remaining += 1
            elif rec.trust_tier == "expired":
                expired_ids.append(bundle_id)
            elif rec.trust_tier == "superseded":
                superseded_ids.append(bundle_id)

        return PruneReport(
            expired_ids=sorted(expired_ids),
            superseded_ids=sorted(superseded_ids),
            active_remaining=active_remaining,
        )

    def active_bundles(
        self,
        *,
        artifact_type: str | None = None,
        domain_tag: str | None = None,
        now_utc: str | None = None,
    ) -> list[BundleRecord]:
        """Return sorted active (``locally_verified``) records matching optional filters."""
        effective_now = _utc_now_iso() if now_utc is None else now_utc
        now_dt = _parse_iso_utc(effective_now, "now_utc")
        results: list[BundleRecord] = []
        for bundle_id in sorted(self._records):
            rec = self._records[bundle_id]
            if rec.trust_tier != "locally_verified":
                continue
            if _parse_iso_utc(rec.bundle.expiry_utc, "expiry_utc") <= now_dt:
                continue
            if artifact_type is not None and rec.bundle.artifact_type != artifact_type:
                continue
            if domain_tag is not None:
                tags = rec.bundle.payload.get("domain_tags")
                if not isinstance(tags, list) or domain_tag not in tags:
                    continue
            results.append(rec)
        return results

    def get_record(self, bundle_id: str) -> BundleRecord | None:
        """Return the registry record for ``bundle_id``, or ``None`` if absent."""
        return self._records.get(bundle_id)

    def sync_from_directory(
        self,
        directory: Path | str,
        *,
        now_utc: str | None = None,
    ) -> SyncReport:
        """Deterministically import all ``.json`` and ``.jsonl`` bundles under ``directory``."""
        root_input = Path(directory)
        if root_input.is_symlink():
            raise IntegrityError("Sync directory must not be a symlink")
        if not root_input.exists() or not root_input.is_dir():
            raise IntegrityError(f"Sync directory does not exist or is not a directory: {root_input}")
        root_resolved = root_input.resolve()

        effective_now_iso = _utc_now_iso() if now_utc is None else now_utc
        _parse_iso_utc(effective_now_iso, "now_utc")

        report = SyncReport()
        superseded_seen: set[str] = set()

        def _process_one(source_label: str, item: Any) -> None:
            pre_superseded = {
                bid for bid, rec in self._records.items() if rec.trust_tier == "superseded"
            }
            pre_ids = set(self._records.keys())
            try:
                rec = self.import_bundle(item, now_utc=effective_now_iso)
            except HygieneViolationError as exc:
                report.rejected_hygiene.append({
                    "source": source_label,
                    "codes": [v.code for v in exc.violations],
                    "field_paths": [v.field_path for v in exc.violations],
                })
                return
            except IntegrityError as exc:
                report.rejected_integrity.append({
                    "source": source_label,
                    "error": str(exc),
                })
                return

            if rec.bundle.bundle_id in pre_ids:
                report.duplicates.append(rec.bundle.bundle_id)
                return

            if rec.trust_tier == "locally_verified":
                report.admitted.append(rec.bundle.bundle_id)
            elif rec.trust_tier == "rejected_local_check":
                report.rejected_local_check.append(rec.bundle.bundle_id)
            elif rec.trust_tier == "expired":
                report.expired.append(rec.bundle.bundle_id)

            post_superseded = {
                bid for bid, r in self._records.items() if r.trust_tier == "superseded"
            }
            for newly_sup in sorted(post_superseded - pre_superseded):
                if newly_sup not in superseded_seen:
                    superseded_seen.add(newly_sup)
                    report.superseded.append(newly_sup)

        for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
            # Reject symlinked subdirectories without traversing them.
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                dpath = Path(dirpath) / dname
                if dpath.is_symlink():
                    report.rejected_integrity.append({
                        "source": str(dpath),
                        "error": "symlink_directory_rejected",
                    })
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                if fpath.is_symlink():
                    report.rejected_integrity.append({
                        "source": str(fpath),
                        "error": "symlink_file_rejected",
                    })
                    continue
                try:
                    resolved = fpath.resolve()
                    resolved.relative_to(root_resolved)
                except (OSError, ValueError):
                    report.rejected_integrity.append({
                        "source": str(fpath),
                        "error": "path_traversal_rejected",
                    })
                    continue

                suffix = fpath.suffix.lower()
                if suffix == ".json":
                    _process_one(str(fpath), fpath)
                elif suffix == ".jsonl":
                    try:
                        lines = fpath.read_text(encoding="utf-8").splitlines()
                    except (OSError, UnicodeDecodeError) as exc:
                        report.rejected_integrity.append({
                            "source": str(fpath),
                            "error": f"failed_to_read_jsonl:{exc}",
                        })
                        continue
                    for line_no, line in enumerate(lines, start=1):
                        stripped = line.strip()
                        if not stripped:
                            continue
                        _process_one(f"{fpath}:{line_no}", stripped)

        return report


class AirgapExportBlockedError(RuntimeError):
    """Raised when tablet export is attempted while airgap_mode is active or export_enabled is not True."""


def _load_tablet_export_cfg(repo_root: Path | str | None = None) -> dict[str, Any]:
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    merged: dict[str, Any] = {}
    for rel in (".ops/fractalpus.json", ".ops/fractalpus.local.json"):
        p = root / rel
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    merged.update(data)
            except (OSError, ValueError):
                pass
    return merged


def assert_tablet_export_allowed(
    cfg: dict[str, Any] | None = None,
    *,
    repo_root: Path | str | None = None,
) -> None:
    """Fail closed unless federated_tablets.export_enabled is True and privacy.airgap_mode is not True."""
    effective = cfg if cfg is not None else _load_tablet_export_cfg(repo_root)
    privacy = effective.get("privacy") if isinstance(effective.get("privacy"), dict) else {}
    if privacy.get("airgap_mode") is True:
        raise AirgapExportBlockedError(
            "Tablet export blocked: privacy.airgap_mode is enabled."
        )
    ft = effective.get("federated_tablets") if isinstance(effective.get("federated_tablets"), dict) else {}
    if ft.get("export_enabled") is not True:
        raise AirgapExportBlockedError(
            "Tablet export blocked: federated_tablets.export_enabled is not True (default-off)."
        )


def export_bundle(
    bundle: FederatedBundle,
    dest_path: Path | str,
    *,
    keyring: PublisherKeyring | None = None,
    key_id: str | None = None,
    forbidden_patterns: Sequence[str] = (),
    append_jsonl: bool = False,
    cfg: dict[str, Any] | None = None,
    repo_root: Path | str | None = None,
) -> Path:
    """Validate, hygiene-scan, optionally sign, and write a bundle safely to disk."""
    assert_tablet_export_allowed(cfg, repo_root=repo_root)
    dest = Path(dest_path)
    if dest.is_symlink():
        raise IntegrityError("Refusing to export bundle to a symlink destination")

    to_export = bundle
    if keyring is not None and key_id is not None:
        to_export = keyring.sign_bundle(bundle, key_id)

    verify_bundle_integrity(to_export, keyring=keyring, require_signature=False)

    violations = scan_bundle_hygiene(to_export.to_dict(), forbidden_patterns=forbidden_patterns)
    if violations:
        raise HygieneViolationError(violations)

    canonical_line = to_export.to_canonical_json()
    dest.parent.mkdir(parents=True, exist_ok=True)

    if append_jsonl:
        with dest.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(canonical_line + "\n")
    else:
        fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=".tmp_bundle_", suffix=".json")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(canonical_line + "\n")
            os.replace(tmp_path, dest)
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise

    return dest


def _load_capsule_input(capsule_or_path: Any) -> Any:
    if isinstance(capsule_or_path, (str, Path)):
        p = Path(capsule_or_path)
        return json.loads(p.read_text(encoding="utf-8"))
    return capsule_or_path


def export_proof_capsule(
    capsule: Any,
    dest_path: Path | str,
    *,
    keyring: Any = None,
    key_id: str | None = None,
    cfg: dict[str, Any] | None = None,
    repo_root: Path | str | None = None,
) -> Path:
    """Sign (optionally) and atomically export a ProofCarryingCapsule to disk."""
    from fractalpus.proof_carrying_capsules import (
        ProofCarryingCapsule,
        sign_proof_capsule,
    )

    assert_tablet_export_allowed(cfg, repo_root=repo_root)
    dest = Path(dest_path)
    if dest.is_symlink():
        raise IntegrityError("Refusing to export proof capsule to a symlink destination")

    to_export = (
        ProofCarryingCapsule.from_dict(capsule)
        if isinstance(capsule, Mapping)
        else capsule
    )
    if keyring is not None and key_id is not None:
        to_export = sign_proof_capsule(to_export, keyring, key_id)

    payload_bytes = canonical_json_bytes(to_export.to_dict())
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent), prefix=".tmp_capsule_", suffix=".json"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload_bytes + b"\n")
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return dest


def verify_proof_capsule(
    capsule_or_path: Any,
    trust_policy: Any,
    *,
    keyring: Any = None,
    now_utc: str | None = None,
) -> Any:
    """Verify a ProofCarryingCapsule (or JSON file path) fail-closed."""
    from fractalpus.proof_carrying_capsules import verify_and_import_capsule

    bundle = _load_capsule_input(capsule_or_path)
    receipt, _ = verify_and_import_capsule(
        bundle,
        trust_policy,
        target_library=None,
        keyring=keyring,
        now_utc=now_utc,
    )
    return receipt


def import_proof_capsule(
    capsule_or_path: Any,
    trust_policy: Any,
    target_library: Any = None,
    *,
    keyring: Any = None,
    ledger: Any = None,
    now_utc: str | None = None,
) -> tuple[Any, list[Any]]:
    """Verify and import a ProofCarryingCapsule into target_library and optional ledger."""
    from fractalpus.proof_carrying_capsules import (
        ProofCarryingCapsule,
        verify_and_import_capsule,
    )

    bundle = _load_capsule_input(capsule_or_path)
    receipt, primitives = verify_and_import_capsule(
        bundle,
        trust_policy,
        target_library=target_library,
        keyring=keyring,
        now_utc=now_utc,
    )
    if ledger is not None and getattr(receipt, "status", None) == "ACCEPTED":
        capsule_obj = (
            ProofCarryingCapsule.from_dict(bundle)
            if isinstance(bundle, Mapping)
            else bundle
        )
        ledger.admit_verified(capsule_obj, receipt)
    return receipt, primitives


def export_web_asset_contract_capsule(
    contract_or_capsule: Any,
    dest_path: Path | str,
    *,
    keyring: Any = None,
    key_id: str | None = None,
    cfg: dict[str, Any] | None = None,
    repo_root: Path | str | None = None,
    **build_kwargs: Any,
) -> Path:
    """Build (if needed), sign (optionally), and atomically export a web asset contract capsule."""
    from fractalpus.contracts.web_asset_contract import (
        build_web_asset_contract_capsule,
    )
    from fractalpus.proof_carrying_capsules import ProofCarryingCapsule

    capsule = (
        contract_or_capsule
        if isinstance(contract_or_capsule, ProofCarryingCapsule)
        else build_web_asset_contract_capsule(keyring=keyring, key_id=key_id, **build_kwargs)
    )
    return export_proof_capsule(
        capsule,
        dest_path,
        keyring=keyring,
        key_id=key_id,
        cfg=cfg,
        repo_root=repo_root,
    )


def verify_web_asset_contract_capsule(
    capsule_or_path: Any,
    trust_policy: Any,
    *,
    keyring: Any = None,
    now_utc: str | None = None,
) -> Any:
    """Verify a web asset contract capsule (or JSON file path) fail-closed."""
    from fractalpus.contracts.web_asset_contract import (
        verify_web_asset_contract_capsule as _verify_web_asset_contract_capsule,
    )

    bundle = _load_capsule_input(capsule_or_path)
    if trust_policy is not None:
        verify_proof_capsule(bundle, trust_policy, keyring=keyring, now_utc=now_utc)
    return _verify_web_asset_contract_capsule(bundle, trust_policy, keyring=keyring, now_utc=now_utc)


def run_web_asset_contract_capsule(
    capsule_or_path: Any = None,
    trust_policy: Any = None,
    *,
    keyring: Any = None,
    now_utc: str | None = None,
    **run_kwargs: Any,
) -> Any:
    """Verify (when trust_policy is given) and run a web asset contract capsule."""
    from fractalpus.contracts.web_asset_contract import (
        run_web_asset_contract_capsule as _run_web_asset_contract_capsule,
    )

    bundle = _load_capsule_input(capsule_or_path) if capsule_or_path is not None else None
    if bundle is not None and trust_policy is not None:
        verify_proof_capsule(bundle, trust_policy, keyring=keyring, now_utc=now_utc)
    return _run_web_asset_contract_capsule(bundle, trust_policy=trust_policy, keyring=keyring, **run_kwargs)


def verify_bundle_merkle_inclusion(
    bundle: FederatedBundle | Mapping[str, Any] | str,
    proof: Any,
    *,
    expected_root: str | None = None,
) -> bool:
    """Verify an RFC 6962 Merkle inclusion proof for a bundle, mapping, or 64-hex leaf hash."""
    try:
        from fractalpus.merkle_provenance import (
            InclusionProof,
            hash_leaf,
            verify_inclusion_proof,
        )

        if isinstance(proof, InclusionProof):
            proof_obj = proof
        elif isinstance(proof, Mapping):
            proof_obj = InclusionProof.from_dict(proof)
        else:
            return False

        verification = verify_inclusion_proof(proof_obj)
        if not verification.valid:
            return False

        if expected_root is not None:
            if not isinstance(expected_root, str) or not expected_root.strip():
                return False
            if not hmac.compare_digest(
                proof_obj.merkle_root.lower(), expected_root.strip().lower()
            ):
                return False

        proof_leaf = proof_obj.leaf_hash.lower()
        if isinstance(bundle, FederatedBundle):
            candidates = (
                hash_leaf(bundle.to_dict()).lower(),
                hash_leaf(bundle.unsigned_body()).lower(),
            )
            return any(hmac.compare_digest(proof_leaf, cand) for cand in candidates)
        if isinstance(bundle, Mapping):
            return hmac.compare_digest(proof_leaf, hash_leaf(dict(bundle)).lower())
        if isinstance(bundle, str):
            normalized = bundle.strip().lower()
            if not _HEX64_RE.match(normalized):
                return False
            return hmac.compare_digest(proof_leaf, normalized)
        return False
    except Exception:
        return False


@dataclass(frozen=True)
class DownstreamActivationReceipt:
    """Fail-closed receipt emitted by ``verify_downstream_activation_gate``."""

    allowed: bool
    artifact_kind: str
    artifact_id: str
    latency_ms: float
    within_50ms_budget: bool
    signature_valid: bool | None
    merkle_valid: bool | None
    privacy_clean: bool
    witness_replay_ok: bool | None
    violations: tuple[dict[str, str], ...] = ()
    verified_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": bool(self.allowed),
            "artifact_kind": str(self.artifact_kind),
            "artifact_id": str(self.artifact_id),
            "latency_ms": float(self.latency_ms),
            "within_50ms_budget": bool(self.within_50ms_budget),
            "signature_valid": self.signature_valid,
            "merkle_valid": self.merkle_valid,
            "privacy_clean": bool(self.privacy_clean),
            "witness_replay_ok": self.witness_replay_ok,
            "violations": [dict(v) for v in self.violations],
            "verified_utc": str(self.verified_utc),
        }


def _detect_artifact_kind(obj: Any, raw: Mapping[str, Any]) -> str:
    cls_name = type(obj).__name__
    if cls_name == "CartridgeV1":
        return "cartridge"
    if isinstance(obj, FederatedBundle):
        return "federated_tablet"
    if cls_name in ("ProofCarryingCapsule", "ProofCarryingCapsuleV1"):
        return "proof_capsule"

    if (
        "cartridge_id" in raw
        or ("overlays" in raw and "squads" in raw)
        or "bundle_sha256" in raw
        or "domain_name" in raw
    ):
        return "cartridge"
    if (
        "artifact_type" in raw
        and "publisher_id" in raw
        and "bundle_id" in raw
        and "payload" in raw
    ):
        return "federated_tablet"
    if "capsule_id" in raw and (
        "primitives" in raw
        or "primitive" in raw
        or "proof_certificate" in raw
        or "golden_vectors" in raw
        or "schema_version" in raw
        or "merkle_root" in raw
        or "merkle_bundle" in raw
        or "leaves" in raw
        or "merkle_proofs" in raw
    ):
        return "proof_capsule"
    return "unknown"


def _verify_detached_signature_any_keyring(
    *,
    keyring: Any,
    signature: Mapping[str, Any],
    payload_bytes: bytes,
    bundle: FederatedBundle | None = None,
) -> bool:
    if keyring is None:
        return False
    if bundle is not None:
        verify_bundle_fn = getattr(keyring, "verify_bundle", None)
        if callable(verify_bundle_fn):
            try:
                return bool(verify_bundle_fn(bundle))
            except Exception:
                return False
        verify_sig_fn = getattr(keyring, "verify_signature", None)
        if callable(verify_sig_fn):
            try:
                return bool(verify_sig_fn(bundle))
            except Exception:
                return False

    verify_fn = getattr(keyring, "verify", None)
    if callable(verify_fn):
        alg = str(signature.get("algorithm", ""))
        key_id = str(signature.get("key_id", ""))
        sig_hex = str(signature.get("sig_hex") or signature.get("digest") or "")
        if not alg or not key_id or not sig_hex:
            return False
        try:
            return bool(verify_fn(alg, key_id, payload_bytes, sig_hex))
        except Exception:
            return False
    return False


def _replay_ast_witnesses_bounded(
    witnesses: Any,
    *,
    max_replay_steps: int,
    max_latency_ms: float,
) -> tuple[bool, list[dict[str, str]]]:
    """Run bounded AST witness replay if witnesses are present; fail closed on any error."""
    if not isinstance(witnesses, Sequence) or isinstance(witnesses, (str, bytes)):
        return False, [
            {
                "code": "invalid_ast_witnesses",
                "path": "$.ast_witnesses",
                "detail": "ast_witnesses must be a sequence of witness mappings.",
            }
        ]
    try:
        from fractalpus.proof_carrying_capsules import _eval_ast_sandboxed
    except Exception as exc:
        return False, [
            {
                "code": "witness_replay_unavailable",
                "path": "$.ast_witnesses",
                "detail": f"Bounded AST replay sandbox unavailable: {exc}",
            }
        ]

    deadline_ns = time.perf_counter_ns() + int(max(1.0, float(max_latency_ms)) * 1_000_000)
    violations: list[dict[str, str]] = []
    for idx, item in enumerate(witnesses):
        if not isinstance(item, Mapping):
            violations.append(
                {
                    "code": "invalid_ast_witness",
                    "path": f"$.ast_witnesses[{idx}]",
                    "detail": "AST witness entry must be a mapping.",
                }
            )
            continue
        body = item.get("body") or item.get("ast")
        env = item.get("env") or item.get("inputs") or {}
        if not isinstance(body, Mapping) or not isinstance(env, Mapping):
            violations.append(
                {
                    "code": "invalid_ast_witness",
                    "path": f"$.ast_witnesses[{idx}]",
                    "detail": "AST witness must provide mapping 'body' and 'env'.",
                }
            )
            continue
        expected = item.get("expected")
        tol = float(item.get("tol", 1e-6))
        try:
            actual = _eval_ast_sandboxed(
                dict(body),
                {str(k): float(v) for k, v in env.items()},
                max_steps=max_replay_steps,
                deadline_ns=deadline_ns,
            )
        except Exception as exc:
            violations.append(
                {
                    "code": "witness_replay_failed",
                    "path": f"$.ast_witnesses[{idx}]",
                    "detail": f"AST witness replay failed: {exc}",
                }
            )
            continue
        if expected is not None and abs(float(actual) - float(expected)) > tol:
            violations.append(
                {
                    "code": "witness_replay_mismatch",
                    "path": f"$.ast_witnesses[{idx}]",
                    "detail": "AST witness replay output did not match expected value.",
                }
            )
    return (len(violations) == 0), violations


def verify_downstream_activation_gate(
    artifact_or_path: Any,
    *,
    keyring: Any = None,
    trust_policy: Any = None,
    require_signature: bool = False,
    require_merkle_proof: bool = False,
    merkle_proof: Any = None,
    expected_merkle_root: str | None = None,
    enforce_latency_budget: bool = True,
    max_latency_ms: float = 50.0,
    max_replay_steps: int = 250,
    now_utc: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> DownstreamActivationReceipt:
    """Fail-closed <50ms zero-trust downstream activation gate for cartridges, tablets, and capsules."""
    start_ns = time.perf_counter_ns()
    verified_ts = now_utc or _utc_now_iso()
    violations: list[dict[str, str]] = []

    trusted_key_ids: tuple[str, ...] = tuple(
        str(k) for k in (getattr(trust_policy, "trusted_key_ids", ()) or ())
    )
    revoked_key_ids: tuple[str, ...] = tuple(
        str(k) for k in (getattr(trust_policy, "revoked_key_ids", ()) or ())
    )
    effective_require_signature = bool(
        require_signature or getattr(trust_policy, "require_signature", False)
    )

    def _finalize(
        *,
        allowed: bool,
        artifact_kind: str,
        artifact_id: str,
        signature_valid: bool | None,
        merkle_valid: bool | None,
        privacy_clean: bool,
        witness_replay_ok: bool | None,
    ) -> DownstreamActivationReceipt:
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
        within_budget = elapsed_ms < float(max_latency_ms)
        final_allowed = bool(allowed) and len(violations) == 0 and bool(privacy_clean)
        if enforce_latency_budget and not within_budget:
            violations.append(
                {
                    "code": "latency_budget_exceeded",
                    "path": "$",
                    "detail": (
                        f"Verification latency {elapsed_ms:.2f}ms exceeded "
                        f"budget {float(max_latency_ms):.2f}ms."
                    ),
                }
            )
            final_allowed = False
        return DownstreamActivationReceipt(
            allowed=final_allowed,
            artifact_kind=artifact_kind,
            artifact_id=artifact_id,
            latency_ms=elapsed_ms,
            within_50ms_budget=within_budget,
            signature_valid=signature_valid,
            merkle_valid=merkle_valid,
            privacy_clean=bool(privacy_clean),
            witness_replay_ok=witness_replay_ok,
            violations=tuple(violations),
            verified_utc=verified_ts,
        )

    # 1. Load & validate input shape fail-closed
    raw: dict[str, Any]
    if isinstance(artifact_or_path, (Path, str)):
        path = Path(artifact_or_path)
        if path.is_symlink():
            violations.append(
                {
                    "code": "symlink_rejected",
                    "path": str(path),
                    "detail": "Refusing to verify symlinked artifact file.",
                }
            )
            return _finalize(
                allowed=False,
                artifact_kind="unknown",
                artifact_id="",
                signature_valid=None,
                merkle_valid=None,
                privacy_clean=False,
                witness_replay_ok=None,
            )
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            violations.append(
                {
                    "code": "unreadable_file",
                    "path": str(path),
                    "detail": f"Failed to read artifact file: {exc}",
                }
            )
            return _finalize(
                allowed=False,
                artifact_kind="unknown",
                artifact_id="",
                signature_valid=None,
                merkle_valid=None,
                privacy_clean=False,
                witness_replay_ok=None,
            )
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            violations.append(
                {
                    "code": "invalid_json",
                    "path": str(path),
                    "detail": f"Invalid JSON in artifact file: {exc}",
                }
            )
            return _finalize(
                allowed=False,
                artifact_kind="unknown",
                artifact_id="",
                signature_valid=None,
                merkle_valid=None,
                privacy_clean=False,
                witness_replay_ok=None,
            )
        if not isinstance(parsed, Mapping):
            violations.append(
                {
                    "code": "invalid_top_level_type",
                    "path": "$",
                    "detail": f"Expected JSON object, got {type(parsed).__name__}.",
                }
            )
            return _finalize(
                allowed=False,
                artifact_kind="unknown",
                artifact_id="",
                signature_valid=None,
                merkle_valid=None,
                privacy_clean=False,
                witness_replay_ok=None,
            )
        raw = dict(parsed)
    elif isinstance(artifact_or_path, FederatedBundle):
        raw = artifact_or_path.to_dict()
    elif isinstance(artifact_or_path, Mapping):
        raw = dict(artifact_or_path)
    elif hasattr(artifact_or_path, "to_dict") and callable(artifact_or_path.to_dict):
        try:
            converted = artifact_or_path.to_dict()
            if not isinstance(converted, Mapping):
                raise TypeError("to_dict() did not return a mapping")
            raw = dict(converted)
        except Exception as exc:
            violations.append(
                {
                    "code": "invalid_artifact_object",
                    "path": "$",
                    "detail": f"Failed to serialize artifact object: {exc}",
                }
            )
            return _finalize(
                allowed=False,
                artifact_kind="unknown",
                artifact_id="",
                signature_valid=None,
                merkle_valid=None,
                privacy_clean=False,
                witness_replay_ok=None,
            )
    else:
        violations.append(
            {
                "code": "unsupported_artifact_type",
                "path": "$",
                "detail": f"Unsupported artifact type: {type(artifact_or_path).__name__}.",
            }
        )
        return _finalize(
            allowed=False,
            artifact_kind="unknown",
            artifact_id="",
            signature_valid=None,
            merkle_valid=None,
            privacy_clean=False,
            witness_replay_ok=None,
        )

    artifact_kind = _detect_artifact_kind(artifact_or_path, raw)
    if artifact_kind == "unknown":
        violations.append(
            {
                "code": "unknown_artifact_kind",
                "path": "$",
                "detail": "Artifact does not match cartridge, federated_tablet, or proof_capsule schema.",
            }
        )
        return _finalize(
            allowed=False,
            artifact_kind="unknown",
            artifact_id="",
            signature_valid=None,
            merkle_valid=None,
            privacy_clean=False,
            witness_replay_ok=None,
        )

    # 2. Hard Privacy Rail leak scan (always enforced across all artifact kinds)
    hygiene_findings = scan_bundle_hygiene(raw)
    privacy_clean = len(hygiene_findings) == 0
    for finding in hygiene_findings:
        violations.append(
            {
                "code": finding.code,
                "path": finding.field_path,
                "detail": finding.detail,
            }
        )

    signature_valid: bool | None = None
    merkle_valid: bool | None = None
    witness_replay_ok: bool | None = None
    artifact_id = ""

    if artifact_kind == "cartridge":
        artifact_id = str(raw.get("cartridge_id") or raw.get("name") or "")
        try:
            from fractalpus.cartridges import verify_cartridge

            sig = inspect.signature(verify_cartridge)
            supported = set(sig.parameters.keys())
            candidate_kwargs: dict[str, Any] = {
                "config": config,
                "keyring": keyring,
                "require_signature": effective_require_signature,
                "require_merkle_proof": require_merkle_proof,
                "merkle_proof": merkle_proof,
                "expected_merkle_root": expected_merkle_root,
                "max_verification_ms": max_latency_ms,
                "max_replay_steps": max_replay_steps,
                "trusted_key_ids": trusted_key_ids,
                "revoked_key_ids": revoked_key_ids,
            }
            call_kwargs = {k: v for k, v in candidate_kwargs.items() if k in supported}
            res = verify_cartridge(raw, **call_kwargs)
            for v in getattr(res, "violations", ()):
                violations.append(
                    {
                        "code": str(getattr(v, "code", "cartridge_violation")),
                        "path": str(getattr(v, "path", "$")),
                        "detail": str(getattr(v, "detail", "")),
                    }
                )
            signature_valid = getattr(res, "signature_valid", None)
            merkle_valid = getattr(res, "merkle_valid", None)
            witness_replay_ok = getattr(res, "witness_replay_ok", None)
            if getattr(res, "privacy_clean", True) is False:
                privacy_clean = False
        except Exception as exc:
            violations.append(
                {
                    "code": "cartridge_verifier_error",
                    "path": "$",
                    "detail": f"Cartridge verifier failed: {exc}",
                }
            )

        # Fallback signature check if verify_cartridge did not evaluate signatures
        raw_sig = raw.get("signature")
        if signature_valid is None and (effective_require_signature or isinstance(raw_sig, Mapping)):
            if not isinstance(raw_sig, Mapping):
                signature_valid = False
                violations.append(
                    {
                        "code": "missing_signature",
                        "path": "$.signature",
                        "detail": "Cartridge signature is required but missing.",
                    }
                )
            else:
                key_id = str(raw_sig.get("key_id", ""))
                if key_id in revoked_key_ids:
                    signature_valid = False
                    violations.append(
                        {
                            "code": "key_revoked",
                            "path": "$.signature.key_id",
                            "detail": f"Signing key {key_id!r} is revoked.",
                        }
                    )
                elif trusted_key_ids and key_id not in trusted_key_ids:
                    signature_valid = False
                    violations.append(
                        {
                            "code": "untrusted_key",
                            "path": "$.signature.key_id",
                            "detail": f"Signing key {key_id!r} is not in trusted_key_ids.",
                        }
                    )
                else:
                    unsigned_cart = {k: v for k, v in raw.items() if k != "signature"}
                    ok_sig = _verify_detached_signature_any_keyring(
                        keyring=keyring,
                        signature=raw_sig,
                        payload_bytes=canonical_json_bytes(unsigned_cart),
                    )
                    signature_valid = ok_sig
                    if not ok_sig:
                        violations.append(
                            {
                                "code": "invalid_signature",
                                "path": "$.signature",
                                "detail": "Cartridge signature verification failed.",
                            }
                        )

        # Fallback Merkle check if verify_cartridge did not evaluate Merkle proof
        effective_proof = merkle_proof if merkle_proof is not None else raw.get("merkle_proof")
        if merkle_valid is None:
            if effective_proof is not None:
                merkle_ok = verify_bundle_merkle_inclusion(
                    raw,
                    effective_proof,
                    expected_root=expected_merkle_root,
                )
                merkle_valid = merkle_ok
                if not merkle_ok:
                    violations.append(
                        {
                            "code": "merkle_inclusion_failed",
                            "path": "$.merkle_proof",
                            "detail": "RFC 6962 Merkle inclusion proof verification failed.",
                        }
                    )
            elif require_merkle_proof:
                merkle_valid = False
                violations.append(
                    {
                        "code": "missing_merkle_proof",
                        "path": "$.merkle_proof",
                        "detail": "Merkle inclusion proof is required but missing.",
                    }
                )

        # Fallback bounded AST witness replay if present and not already checked
        if witness_replay_ok is None and "ast_witnesses" in raw and raw["ast_witnesses"] is not None:
            witness_replay_ok, w_violations = _replay_ast_witnesses_bounded(
                raw["ast_witnesses"],
                max_replay_steps=max_replay_steps,
                max_latency_ms=max_latency_ms,
            )
            violations.extend(w_violations)

        return _finalize(
            allowed=len(violations) == 0,
            artifact_kind="cartridge",
            artifact_id=artifact_id,
            signature_valid=signature_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            witness_replay_ok=witness_replay_ok,
        )

    if artifact_kind == "federated_tablet":
        artifact_id = str(raw.get("bundle_id") or "")
        bundle_obj: FederatedBundle | None = None
        try:
            bundle_obj = (
                artifact_or_path
                if isinstance(artifact_or_path, FederatedBundle)
                else FederatedBundle.from_dict(raw)
            )
            artifact_id = bundle_obj.bundle_id
            verify_bundle_integrity(bundle_obj, keyring=None, require_signature=False)
        except IntegrityError as exc:
            violations.append(
                {
                    "code": "integrity_error",
                    "path": "$",
                    "detail": str(exc),
                }
            )

        # Signature verification
        sig_dict = bundle_obj.signature if bundle_obj is not None else raw.get("signature")
        if not isinstance(sig_dict, Mapping):
            if effective_require_signature:
                signature_valid = False
                violations.append(
                    {
                        "code": "missing_signature",
                        "path": "$.signature",
                        "detail": "Bundle signature is required but missing.",
                    }
                )
        else:
            key_id = str(sig_dict.get("key_id", ""))
            if key_id in revoked_key_ids:
                signature_valid = False
                violations.append(
                    {
                        "code": "key_revoked",
                        "path": "$.signature.key_id",
                        "detail": f"Signing key {key_id!r} is revoked.",
                    }
                )
            elif trusted_key_ids and key_id not in trusted_key_ids:
                signature_valid = False
                violations.append(
                    {
                        "code": "untrusted_key",
                        "path": "$.signature.key_id",
                        "detail": f"Signing key {key_id!r} is not in trusted_key_ids.",
                    }
                )
            elif bundle_obj is not None:
                ok_sig = _verify_detached_signature_any_keyring(
                    keyring=keyring,
                    signature=sig_dict,
                    payload_bytes=_signature_message_bytes(bundle_obj),
                    bundle=bundle_obj,
                )
                signature_valid = ok_sig
                if not ok_sig:
                    violations.append(
                        {
                            "code": "invalid_signature",
                            "path": "$.signature",
                            "detail": "Bundle signature verification failed.",
                        }
                    )
            else:
                signature_valid = False

        # Merkle inclusion proof verification
        remote_claims = raw.get("remote_claims") if isinstance(raw.get("remote_claims"), Mapping) else {}
        effective_proof = (
            merkle_proof
            if merkle_proof is not None
            else (raw.get("merkle_proof") or remote_claims.get("merkle_proof"))
        )
        if effective_proof is not None:
            target_bundle: Any = bundle_obj if bundle_obj is not None else raw
            merkle_ok = verify_bundle_merkle_inclusion(
                target_bundle,
                effective_proof,
                expected_root=expected_merkle_root,
            )
            merkle_valid = merkle_ok
            if not merkle_ok:
                violations.append(
                    {
                        "code": "merkle_inclusion_failed",
                        "path": "$.merkle_proof",
                        "detail": "RFC 6962 Merkle inclusion proof verification failed.",
                    }
                )
        elif require_merkle_proof:
            merkle_valid = False
            violations.append(
                {
                    "code": "missing_merkle_proof",
                    "path": "$.merkle_proof",
                    "detail": "Merkle inclusion proof is required but missing.",
                }
            )

        # Bounded AST witness replay when present
        payload_map = raw.get("payload") if isinstance(raw.get("payload"), Mapping) else {}
        ast_witnesses = raw.get("ast_witnesses")
        if ast_witnesses is None:
            ast_witnesses = payload_map.get("ast_witnesses")
        if ast_witnesses is not None:
            witness_replay_ok, w_violations = _replay_ast_witnesses_bounded(
                ast_witnesses,
                max_replay_steps=max_replay_steps,
                max_latency_ms=max_latency_ms,
            )
            violations.extend(w_violations)

        return _finalize(
            allowed=len(violations) == 0,
            artifact_kind="federated_tablet",
            artifact_id=artifact_id,
            signature_valid=signature_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            witness_replay_ok=witness_replay_ok,
        )

    # artifact_kind == "proof_capsule"
    artifact_id = str(raw.get("capsule_id") or "")

    # ProofCarryingCapsuleV1 4-leaf Merkle release dict detection
    is_v1_merkle_capsule = (
        isinstance(raw, Mapping)
        and "capsule_id" in raw
        and any(k in raw for k in ("merkle_root", "merkle_bundle", "leaves", "merkle_proofs"))
        and "primitives" not in raw
        and "primitive" not in raw
    )
    if is_v1_merkle_capsule:
        # 1. Content-addressed capsule_id check
        capsule_id_raw = raw.get("capsule_id")
        body = {k: v for k, v in raw.items() if k not in ("capsule_id", "signature")}
        try:
            expected_capsule_id = f"sha256:{hashlib.sha256(canonical_json_bytes(body)).hexdigest()}"
        except Exception as exc:
            expected_capsule_id = ""
            violations.append(
                {
                    "code": "capsule_canonicalization_error",
                    "path": "$",
                    "detail": f"Failed to canonicalize ProofCarryingCapsuleV1 body: {exc}",
                }
            )
        if (
            not isinstance(capsule_id_raw, str)
            or not _BUNDLE_ID_RE.match(capsule_id_raw)
            or not expected_capsule_id
            or not hmac.compare_digest(capsule_id_raw, expected_capsule_id)
        ):
            violations.append(
                {
                    "code": "capsule_id_mismatch",
                    "path": "$.capsule_id",
                    "detail": "ProofCarryingCapsuleV1 capsule_id does not match canonical SHA-256 content hash.",
                }
            )

        # 2. Detached signature check
        raw_sig = raw.get("signature")
        if raw_sig is not None or effective_require_signature:
            if not isinstance(raw_sig, Mapping):
                signature_valid = False
                violations.append(
                    {
                        "code": "missing_signature",
                        "path": "$.signature",
                        "detail": "ProofCarryingCapsuleV1 signature is required and must be a mapping.",
                    }
                )
            else:
                sig_alg = raw_sig.get("algorithm")
                sig_key_id = raw_sig.get("key_id")
                sig_hex = raw_sig.get("sig_hex")
                if (
                    not isinstance(sig_alg, str)
                    or not sig_alg.strip()
                    or not isinstance(sig_key_id, str)
                    or not sig_key_id.strip()
                    or not isinstance(sig_hex, str)
                    or not sig_hex
                    or len(sig_hex) % 2 != 0
                    or not re.fullmatch(r"[0-9a-fA-F]+", sig_hex)
                ):
                    signature_valid = False
                    violations.append(
                        {
                            "code": "invalid_signature_format",
                            "path": "$.signature",
                            "detail": "Signature must include non-empty algorithm, key_id, and even-length hex sig_hex.",
                        }
                    )
                elif sig_key_id in revoked_key_ids:
                    signature_valid = False
                    violations.append(
                        {
                            "code": "key_revoked",
                            "path": "$.signature.key_id",
                            "detail": f"Signing key {sig_key_id!r} is revoked.",
                        }
                    )
                elif trusted_key_ids and sig_key_id not in trusted_key_ids:
                    signature_valid = False
                    violations.append(
                        {
                            "code": "untrusted_key",
                            "path": "$.signature.key_id",
                            "detail": f"Signing key {sig_key_id!r} is not in trusted_key_ids.",
                        }
                    )
                elif keyring is None or not callable(getattr(keyring, "verify", None)):
                    signature_valid = False
                    violations.append(
                        {
                            "code": "missing_keyring",
                            "path": "$.signature",
                            "detail": "Keyring with verify() is required to verify ProofCarryingCapsuleV1 signature.",
                        }
                    )
                else:
                    try:
                        signing_bytes = canonical_json_bytes({**body, "capsule_id": capsule_id_raw})
                        ok_sig = bool(keyring.verify(sig_alg, sig_key_id, signing_bytes, sig_hex))
                    except Exception:
                        ok_sig = False
                    signature_valid = ok_sig
                    if not ok_sig:
                        violations.append(
                            {
                                "code": "invalid_signature",
                                "path": "$.signature",
                                "detail": "ProofCarryingCapsuleV1 detached signature verification failed.",
                            }
                        )

        # 3. RFC 6962 Merkle verification
        merkle_ok = True
        try:
            from fractalpus.merkle_provenance import (
                InclusionProof,
                compute_merkle_root,
                hash_leaf,
                verify_inclusion_proof,
            )

            merkle_root_raw = raw.get("merkle_root")
            if not isinstance(merkle_root_raw, str) or not _HEX64_RE.match(merkle_root_raw.strip().lower()):
                merkle_ok = False
                violations.append(
                    {
                        "code": "invalid_merkle_root",
                        "path": "$.merkle_root",
                        "detail": "ProofCarryingCapsuleV1 merkle_root must be a 64-char hex string.",
                    }
                )
                merkle_root_norm = ""
            else:
                merkle_root_norm = merkle_root_raw.strip().lower()
                if expected_merkle_root is not None:
                    if (
                        not isinstance(expected_merkle_root, str)
                        or not expected_merkle_root.strip()
                        or not hmac.compare_digest(merkle_root_norm, expected_merkle_root.strip().lower())
                    ):
                        merkle_ok = False
                        violations.append(
                            {
                                "code": "merkle_root_mismatch",
                                "path": "$.merkle_root",
                                "detail": "ProofCarryingCapsuleV1 merkle_root does not match expected_merkle_root.",
                            }
                        )

            raw_merkle_bundle = raw.get("merkle_bundle")
            has_merkle_bundle = False
            if isinstance(raw_merkle_bundle, Mapping):
                has_merkle_bundle = True
                from fractalpus.merkle_provenance import verify_release_merkle_bundle

                bundle_ver = verify_release_merkle_bundle(raw_merkle_bundle)
                if not bundle_ver.valid:
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "merkle_bundle_invalid",
                            "path": "$.merkle_bundle",
                            "detail": f"RFC 6962 Merkle bundle verification failed: {bundle_ver.reason}",
                        }
                    )
                raw_bundle_root = raw_merkle_bundle.get("merkle_root")
                bundle_root = raw_bundle_root.strip().lower() if isinstance(raw_bundle_root, str) else ""
                if merkle_root_norm and (
                    not bundle_root or not hmac.compare_digest(bundle_root, merkle_root_norm)
                ):
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "merkle_root_mismatch",
                            "path": "$.merkle_bundle.merkle_root",
                            "detail": "merkle_bundle.merkle_root does not match capsule merkle_root.",
                        }
                    )
            elif raw_merkle_bundle is not None:
                merkle_ok = False
                violations.append(
                    {
                        "code": "invalid_merkle_bundle",
                        "path": "$.merkle_bundle",
                        "detail": "ProofCarryingCapsuleV1 merkle_bundle must be a mapping.",
                    }
                )

            raw_proofs = raw.get("merkle_proofs")
            proof_entries: list[Any] = []
            if isinstance(raw_proofs, (list, tuple)):
                proof_entries.extend(raw_proofs)
            elif raw_proofs is not None:
                merkle_ok = False
                violations.append(
                    {
                        "code": "invalid_merkle_proofs",
                        "path": "$.merkle_proofs",
                        "detail": "ProofCarryingCapsuleV1 merkle_proofs must be a list or tuple.",
                    }
                )
            if merkle_proof is not None:
                proof_entries.append(merkle_proof)

            if not has_merkle_bundle and len(proof_entries) == 0:
                merkle_ok = False
                violations.append(
                    {
                        "code": "missing_merkle_proofs",
                        "path": "$.merkle_proofs",
                        "detail": "ProofCarryingCapsuleV1 requires at least one RFC 6962 inclusion proof.",
                    }
                )

            parsed_proofs: list[tuple[Any, InclusionProof]] = []
            for idx, entry in enumerate(proof_entries):
                try:
                    proof_obj = entry if isinstance(entry, InclusionProof) else InclusionProof.from_dict(entry)
                except Exception as exc:
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "invalid_merkle_proof",
                            "path": f"$.merkle_proofs[{idx}]",
                            "detail": f"Failed to parse Merkle inclusion proof: {exc}",
                        }
                    )
                    continue
                if merkle_root_norm and not hmac.compare_digest(proof_obj.merkle_root.lower(), merkle_root_norm):
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "merkle_proof_root_mismatch",
                            "path": f"$.merkle_proofs[{idx}]",
                            "detail": "Inclusion proof merkle_root does not match capsule merkle_root.",
                        }
                    )
                ver = verify_inclusion_proof(proof_obj)
                if not ver.valid:
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "merkle_inclusion_failed",
                            "path": f"$.merkle_proofs[{idx}]",
                            "detail": f"RFC 6962 Merkle inclusion proof failed: {ver.reason}",
                        }
                    )
                parsed_proofs.append((entry, proof_obj))

            if "leaves" in raw and raw["leaves"] is not None:
                leaves_raw = raw["leaves"]
                if not isinstance(leaves_raw, Mapping) or len(leaves_raw) == 0:
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "invalid_leaves",
                            "path": "$.leaves",
                            "detail": "ProofCarryingCapsuleV1 leaves must be a non-empty mapping.",
                        }
                    )
                else:
                    def _leaf_candidates(k: str, v: Any) -> set[str]:
                        cands: set[str] = set()
                        if isinstance(v, str) and _HEX64_RE.match(v.strip().lower()):
                            cands.add(v.strip().lower())
                        if isinstance(v, Mapping):
                            cands.add(hash_leaf(dict(v)).lower())
                        cands.add(hash_leaf({k: v}).lower())
                        cands.add(hash_leaf({"name": k, "value": v}).lower())
                        cands.add(hash_leaf({"name": k, "payload": v}).lower())
                        return cands

                    leaf_cands_by_key: dict[str, set[str]] = {
                        str(k): _leaf_candidates(str(k), v) for k, v in leaves_raw.items()
                    }
                    # Verify named proofs against their corresponding leaf entry
                    for idx, (entry, proof_obj) in enumerate(parsed_proofs):
                        if isinstance(entry, Mapping):
                            leaf_key = entry.get("leaf_name") or entry.get("section") or entry.get("name")
                            if isinstance(leaf_key, str) and leaf_key in leaf_cands_by_key:
                                if proof_obj.leaf_hash.lower() not in leaf_cands_by_key[leaf_key]:
                                    merkle_ok = False
                                    violations.append(
                                        {
                                            "code": "merkle_leaf_hash_mismatch",
                                            "path": f"$.leaves.{leaf_key}",
                                            "detail": f"Recomputed leaf hash for {leaf_key!r} does not match inclusion proof.",
                                        }
                                    )
                    # Verify every leaf entry matches at least one verified proof leaf_hash
                    proof_leaf_hashes = {proof_obj.leaf_hash.lower() for _, proof_obj in parsed_proofs}
                    for k, cands in leaf_cands_by_key.items():
                        if not (cands & proof_leaf_hashes):
                            merkle_ok = False
                            violations.append(
                                {
                                    "code": "merkle_leaf_tampered",
                                    "path": f"$.leaves.{k}",
                                    "detail": f"Leaf {k!r} does not match any Merkle inclusion proof leaf_hash.",
                                }
                            )

            if parsed_proofs and merkle_root_norm:
                by_seq: dict[int, InclusionProof] = {}
                for _, proof_obj in parsed_proofs:
                    by_seq[proof_obj.seq] = proof_obj
                sorted_proofs = [by_seq[s] for s in sorted(by_seq.keys())]
                tree_size = sorted_proofs[0].tree_size
                if len(sorted_proofs) == tree_size and sorted(by_seq.keys()) == list(range(tree_size)):
                    recomputed_root = compute_merkle_root([p.leaf_hash for p in sorted_proofs]).lower()
                    if not hmac.compare_digest(recomputed_root, merkle_root_norm):
                        merkle_ok = False
                        violations.append(
                            {
                                "code": "merkle_root_recompute_mismatch",
                                "path": "$.merkle_root",
                                "detail": "Recomputed Merkle root from proofs does not match capsule merkle_root.",
                            }
                        )
        except Exception as exc:
            merkle_ok = False
            violations.append(
                {
                    "code": "merkle_verification_error",
                    "path": "$.merkle_proofs",
                    "detail": f"ProofCarryingCapsuleV1 Merkle verification failed: {exc}",
                }
            )

        merkle_valid = merkle_ok
        return _finalize(
            allowed=len(violations) == 0,
            artifact_kind="proof_capsule",
            artifact_id=artifact_id,
            signature_valid=signature_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            witness_replay_ok=witness_replay_ok,
        )

    try:
        from fractalpus.proof_carrying_capsules import (
            CapsuleTrustPolicy,
            verify_and_import_capsule,
        )

        if isinstance(trust_policy, CapsuleTrustPolicy):
            effective_policy = trust_policy
        else:
            effective_policy = CapsuleTrustPolicy(
                trusted_key_ids=trusted_key_ids,
                revoked_key_ids=revoked_key_ids,
                require_signature=effective_require_signature,
                max_replay_steps=max_replay_steps,
                max_replay_budget_ms=float(max_latency_ms),
            )
        cap_receipt, _ = verify_and_import_capsule(
            raw,
            effective_policy,
            target_library=None,
            keyring=keyring,
            now_utc=verified_ts,
        )
        artifact_id = str(cap_receipt.capsule_id or artifact_id)
        if raw.get("signature") is not None or effective_policy.require_signature:
            signature_valid = bool(cap_receipt.signature_valid)
        else:
            signature_valid = None
        if not cap_receipt.leakage_clean:
            privacy_clean = False
        if cap_receipt.witness_total_count > 0:
            witness_replay_ok = (
                cap_receipt.witness_pass_count == cap_receipt.witness_total_count
            )
        elif cap_receipt.status == "ACCEPTED":
            witness_replay_ok = True
        else:
            witness_replay_ok = False
        if cap_receipt.status != "ACCEPTED":
            violations.append(
                {
                    "code": str(cap_receipt.reject_reason or "capsule_rejected"),
                    "path": "$",
                    "detail": f"Proof capsule rejected: {cap_receipt.reject_reason}",
                }
            )
    except Exception as exc:
        witness_replay_ok = False
        violations.append(
            {
                "code": "capsule_verifier_error",
                "path": "$",
                "detail": f"Proof capsule verification failed: {exc}",
            }
        )

    effective_proof = merkle_proof if merkle_proof is not None else raw.get("merkle_proof")
    if effective_proof is not None:
        merkle_ok = verify_bundle_merkle_inclusion(
            raw,
            effective_proof,
            expected_root=expected_merkle_root,
        )
        merkle_valid = merkle_ok
        if not merkle_ok:
            violations.append(
                {
                    "code": "merkle_inclusion_failed",
                    "path": "$.merkle_proof",
                    "detail": "RFC 6962 Merkle inclusion proof verification failed.",
                }
            )
    elif require_merkle_proof:
        merkle_valid = False
        violations.append(
            {
                "code": "missing_merkle_proof",
                "path": "$.merkle_proof",
                "detail": "Merkle inclusion proof is required but missing.",
            }
        )

    return _finalize(
        allowed=len(violations) == 0,
        artifact_kind="proof_capsule",
        artifact_id=artifact_id,
        signature_valid=signature_valid,
        merkle_valid=merkle_valid,
        privacy_clean=privacy_clean,
        witness_replay_ok=witness_replay_ok,
    )


def _run_self_test() -> int:
    sample = {"b": 2, "a": 1}
    if canonical_json_bytes(sample) != b'{"a":1,"b":2}':
        return 1
    if not compute_bundle_id(sample).startswith("sha256:"):
        return 1
    print(json.dumps({"status": "ok", "module": "fractalpus.federated_tablets"}))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for federated_tablets and proof-carrying capsules."""
    parser = argparse.ArgumentParser(prog="fractalpus.federated_tablets")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in self-test and exit.",
    )
    subparsers = parser.add_subparsers(dest="command")

    p_export = subparsers.add_parser("export-capsule", help="Export a proof capsule.")
    p_export.add_argument("--input", required=True, help="Input capsule JSON path.")
    p_export.add_argument("--output", required=True, help="Output capsule JSON path.")
    p_export.add_argument(
        "--allow-export",
        action="store_true",
        help="Override federated_tablets.export_enabled for explicit CLI export.",
    )

    p_verify = subparsers.add_parser("verify-capsule", help="Verify a proof capsule.")
    p_verify.add_argument("--input", required=True, help="Input capsule JSON path.")
    p_verify.add_argument(
        "--allow-unsigned",
        action="store_true",
        help="Allow unsigned capsules during verification.",
    )

    p_import = subparsers.add_parser("import-capsule", help="Import a proof capsule.")
    p_import.add_argument("--input", required=True, help="Input capsule JSON path.")
    p_import.add_argument("--ledger", default=None, help="Optional CapsuleLedger path.")
    p_import.add_argument(
        "--allow-unsigned",
        action="store_true",
        help="Allow unsigned capsules during import.",
    )

    for sub in (p_export, p_verify, p_import):
        sub.add_argument(
            "--keyring-json",
            default=None,
            help="Path to JSON file mapping {key_id: secret_str}.",
        )
        sub.add_argument("--key-id", default=None, help="HMAC key ID.")
        sub.add_argument("--secret", default=None, help="HMAC secret string.")

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.self_test:
        return _run_self_test()

    keyring_keys: dict[str, str] = {}
    if getattr(args, "keyring_json", None):
        loaded_keys = json.loads(Path(args.keyring_json).read_text(encoding="utf-8"))
        if isinstance(loaded_keys, Mapping):
            keyring_keys.update({str(k): str(v) for k, v in loaded_keys.items()})
    if getattr(args, "key_id", None) and getattr(args, "secret", None) is not None:
        keyring_keys[str(args.key_id)] = str(args.secret)

    keyring = None
    if keyring_keys:
        from fractalpus.proof_carrying_capsules import CapsuleKeyring

        keyring = CapsuleKeyring(hmac_keys=keyring_keys)

    if args.command == "export-capsule":
        raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
        cfg = {"federated_tablets": {"export_enabled": True}} if args.allow_export else None
        dest = export_proof_capsule(
            raw,
            args.output,
            keyring=keyring,
            key_id=args.key_id,
            cfg=cfg,
        )
        print(json.dumps({"status": "exported", "path": str(dest)}))
        return 0

    if args.command in ("verify-capsule", "import-capsule"):
        from fractalpus.proof_carrying_capsules import (
            CapsuleLedger,
            CapsuleTrustPolicy,
        )

        policy = CapsuleTrustPolicy(
            trusted_key_ids=tuple(keyring_keys.keys()),
            require_signature=not args.allow_unsigned,
        )
        if args.command == "verify-capsule":
            receipt = verify_proof_capsule(args.input, policy, keyring=keyring)
        else:
            ledger = CapsuleLedger(args.ledger) if args.ledger else None
            receipt, _ = import_proof_capsule(
                args.input, policy, keyring=keyring, ledger=ledger
            )
        print(
            json.dumps(
                {
                    "status": receipt.status,
                    "capsule_id": receipt.capsule_id,
                    "reject_reason": receipt.reject_reason,
                }
            )
        )
        return 0 if receipt.status == "ACCEPTED" else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
