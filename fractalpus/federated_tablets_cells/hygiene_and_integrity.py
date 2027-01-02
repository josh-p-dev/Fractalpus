"""Hygiene scanning, schema validation, and integrity verification for federated tablets."""
from __future__ import annotations

import copy
import hmac
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _BUNDLE_ID_RE,
    _HEX64_RE,
    IntegrityError,
    _is_placeholder_user,
    _is_valid_ipv4_octets,
    _parse_iso_utc,
    _require_non_empty_str,
    _require_str_list,
    _validate_signature_shape,
    canonical_json_bytes,
    compute_bundle_id,
)

if TYPE_CHECKING:
    from fractalpus.federated_tablets_cells.bundle_and_registry import (
        FederatedBundle,
        PublisherKeyring,
    )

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

    if supersedes_bundle_id is not None and (
        not isinstance(supersedes_bundle_id, str)
        or not _BUNDLE_ID_RE.match(supersedes_bundle_id)
    ):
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
    target = obj
    if not isinstance(obj, (dict, list, tuple, str, bytes, type(None))):
        from fractalpus.federated_tablets_cells.bundle_and_registry import (
            FederatedBundle,
        )

        if isinstance(obj, FederatedBundle):
            target = obj.to_dict()
    compiled_custom = [
        re.compile(re.escape(pat), re.IGNORECASE)
        for pat in forbidden_patterns
        if isinstance(pat, str) and pat
    ]
    violations: list[HygieneViolation] = []
    _scan_recursive(target, "$", compiled_custom, violations)
    return violations


def verify_bundle_integrity(
    bundle: FederatedBundle,
    *,
    keyring: PublisherKeyring | None = None,
    require_signature: bool = False,
) -> None:
    """Validate bundle schema, content-addressed ID, and optional/required signature."""
    from fractalpus.federated_tablets_cells.bundle_and_registry import FederatedBundle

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
    elif (
        validated_sig is not None
        and keyring is not None
        and not keyring.verify_signature(bundle)
    ):
        raise IntegrityError("Bundle signature verification failed")
