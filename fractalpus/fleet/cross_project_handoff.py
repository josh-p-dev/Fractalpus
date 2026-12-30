"""Live cross-project task handoff and context relay over the Bucket-A airlock.

Pure Python stdlib implementation with zero external binary dependencies and
zero invented concurrency caps. Enforces fail-closed scanning of every string
field and key before creating relay directories or writing any envelope or
receipt to disk.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import re
import tempfile
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"

RELAY_ROOT_REL = Path(".ops") / "fleet_relay"
INBOX_REL = RELAY_ROOT_REL / "inbox"
RECEIPTS_REL = RELAY_ROOT_REL / "receipts"
PROCESSED_REL = RELAY_ROOT_REL / "processed"

VALID_VISIBILITIES = frozenset({"private", "public"})
VALID_RECEIPT_STATUSES = frozenset({"accepted", "completed", "failed", "rejected"})

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_safe_token(value: str, label: str = "identifier") -> str:
    """Validate that an ID is safe for use as a filename stem (no path traversal)."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")
    if "/" in value or "\\" in value or ".." in value or not _SAFE_TOKEN_RE.match(value):
        raise ValueError(
            f"Unsafe {label}: must match {_SAFE_TOKEN_RE.pattern} without path separators or '..'"
        )
    return value


def _redact_match(rule_id: str, matched_text: str) -> str:
    """Return a safe redacted excerpt that never exposes raw secret material."""
    prefix_match = re.match(r"^(ghp_|github_pat_|gho_|ghu_|ghs_|sk-|AIza|AKIA|ASIA)", matched_text)
    if prefix_match:
        return f"{prefix_match.group(1)}***"
    return f"<REDACTED:{rule_id}>"


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    length = len(text)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


@dataclass(frozen=True)
class AirlockViolation:
    """A single fail-closed Bucket-A airlock finding with redacted excerpt."""

    rule_id: str
    field_path: str
    category: str
    message: str
    redacted_excerpt: str


class BucketAAirlockError(ValueError):
    """Raised when a handoff or receipt fails Bucket-A airlock checks."""

    def __init__(self, violations: Iterable[AirlockViolation], summary: str | None = None) -> None:
        self.violations: tuple[AirlockViolation, ...] = tuple(violations)
        if summary is None:
            details = "; ".join(
                f"{v.rule_id} at {v.field_path} ({v.category}: {v.redacted_excerpt})"
                for v in self.violations
            )
            summary = f"Bucket-A airlock rejected payload with {len(self.violations)} violation(s): {details}"
        super().__init__(summary)


class HandoffIntegrityError(BucketAAirlockError):
    """Raised on SHA-256 digest, schema version, or correlation ID mismatch."""


def compute_canonical_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over payload excluding ``content_sha256``."""
    digest_input = {k: v for k, v in payload.items() if k != "content_sha256"}
    canonical = json.dumps(
        digest_input,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass
class TaskHandoffEnvelope:
    """Schema-versioned cross-project task handoff envelope."""

    handoff_id: str
    correlation_id: str
    source_repo: str
    source_visibility: str
    target_repo: str
    target_visibility: str
    task_title: str
    task_instructions: str
    context_payload: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_utc_now_iso)
    content_sha256: str = ""
    schema_version: str = SCHEMA_VERSION

    def to_dict(self, *, include_digest: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "handoff_id": self.handoff_id,
            "correlation_id": self.correlation_id,
            "source_repo": self.source_repo,
            "source_visibility": self.source_visibility,
            "target_repo": self.target_repo,
            "target_visibility": self.target_visibility,
            "task_title": self.task_title,
            "task_instructions": self.task_instructions,
            "context_payload": self.context_payload,
            "created_at": self.created_at,
        }
        if include_digest:
            data["content_sha256"] = self.content_sha256 or compute_canonical_sha256(data)
        return data

    def with_computed_digest(self) -> TaskHandoffEnvelope:
        digest = compute_canonical_sha256(self.to_dict(include_digest=False))
        return dataclasses.replace(self, content_sha256=digest)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TaskHandoffEnvelope:
        required = (
            "handoff_id",
            "correlation_id",
            "source_repo",
            "source_visibility",
            "target_repo",
            "target_visibility",
            "task_title",
            "task_instructions",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise HandoffIntegrityError(
                [
                    AirlockViolation(
                        rule_id="MISSING_FIELD",
                        field_path=k,
                        category="integrity",
                        message=f"Missing required envelope field '{k}'",
                        redacted_excerpt=f"<MISSING:{k}>",
                    )
                    for k in missing
                ]
            )
        return cls(
            schema_version=str(data.get("schema_version", "")),
            handoff_id=str(data["handoff_id"]),
            correlation_id=str(data["correlation_id"]),
            source_repo=str(data["source_repo"]),
            source_visibility=str(data["source_visibility"]),
            target_repo=str(data["target_repo"]),
            target_visibility=str(data["target_visibility"]),
            task_title=str(data["task_title"]),
            task_instructions=str(data["task_instructions"]),
            context_payload=dict(data.get("context_payload", {})),
            created_at=str(data.get("created_at", "")),
            content_sha256=str(data.get("content_sha256", "")),
        )


@dataclass
class HandoffReceipt:
    """Schema-versioned receipt emitted by the target repo back to the source repo."""

    receipt_id: str
    handoff_id: str
    correlation_id: str
    source_repo: str
    target_repo: str
    status: str
    summary: str
    artifacts: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_utc_now_iso)
    content_sha256: str = ""
    schema_version: str = SCHEMA_VERSION

    def to_dict(self, *, include_digest: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "handoff_id": self.handoff_id,
            "correlation_id": self.correlation_id,
            "source_repo": self.source_repo,
            "target_repo": self.target_repo,
            "status": self.status,
            "summary": self.summary,
            "artifacts": list(self.artifacts),
            "metadata": self.metadata,
            "created_at": self.created_at,
        }
        if include_digest:
            data["content_sha256"] = self.content_sha256 or compute_canonical_sha256(data)
        return data

    def with_computed_digest(self) -> HandoffReceipt:
        digest = compute_canonical_sha256(self.to_dict(include_digest=False))
        return dataclasses.replace(self, content_sha256=digest)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HandoffReceipt:
        required = (
            "receipt_id",
            "handoff_id",
            "correlation_id",
            "source_repo",
            "target_repo",
            "status",
            "summary",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise HandoffIntegrityError(
                [
                    AirlockViolation(
                        rule_id="MISSING_FIELD",
                        field_path=k,
                        category="integrity",
                        message=f"Missing required receipt field '{k}'",
                        redacted_excerpt=f"<MISSING:{k}>",
                    )
                    for k in missing
                ]
            )
        return cls(
            schema_version=str(data.get("schema_version", "")),
            receipt_id=str(data["receipt_id"]),
            handoff_id=str(data["handoff_id"]),
            correlation_id=str(data["correlation_id"]),
            source_repo=str(data["source_repo"]),
            target_repo=str(data["target_repo"]),
            status=str(data["status"]),
            summary=str(data["summary"]),
            artifacts=list(data.get("artifacts", [])),
            metadata=dict(data.get("metadata", {})),
            created_at=str(data.get("created_at", "")),
            content_sha256=str(data.get("content_sha256", "")),
        )


@dataclass
class HandoffPackage:
    """Schema-versioned, airlock-verified cross-project handoff package."""

    package_id: str
    source_repo: str
    source_visibility: str
    target_repo: str
    target_visibility: str
    release_tag: str
    expected_version: str
    artifacts: list[str] = field(default_factory=list)
    context_payload: dict[str, Any] = field(default_factory=dict)
    envelope_id: str = ""
    correlation_id: str = ""
    created_at: str = field(default_factory=_utc_now_iso)
    content_sha256: str = ""
    schema_version: str = SCHEMA_VERSION

    def to_dict(self, *, include_digest: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "package_id": self.package_id,
            "source_repo": self.source_repo,
            "source_visibility": self.source_visibility,
            "target_repo": self.target_repo,
            "target_visibility": self.target_visibility,
            "release_tag": self.release_tag,
            "expected_version": self.expected_version,
            "artifacts": list(self.artifacts),
            "context_payload": dict(self.context_payload),
            "envelope_id": self.envelope_id,
            "correlation_id": self.correlation_id,
            "created_at": self.created_at,
        }
        if include_digest:
            data["content_sha256"] = self.content_sha256 or compute_canonical_sha256(data)
        return data

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent, ensure_ascii=False) + "\n"

    def with_computed_digest(self) -> HandoffPackage:
        digest = compute_canonical_sha256(self.to_dict(include_digest=False))
        return dataclasses.replace(self, content_sha256=digest)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HandoffPackage:
        required = (
            "package_id",
            "source_repo",
            "source_visibility",
            "target_repo",
            "target_visibility",
            "release_tag",
            "expected_version",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise HandoffIntegrityError(
                [
                    AirlockViolation(
                        rule_id="MISSING_FIELD",
                        field_path=k,
                        category="integrity",
                        message=f"Missing required package field '{k}'",
                        redacted_excerpt=f"<MISSING:{k}>",
                    )
                    for k in missing
                ]
            )
        return cls(
            schema_version=str(data.get("schema_version", "")),
            package_id=str(data["package_id"]),
            source_repo=str(data["source_repo"]),
            source_visibility=str(data["source_visibility"]),
            target_repo=str(data["target_repo"]),
            target_visibility=str(data["target_visibility"]),
            release_tag=str(data["release_tag"]),
            expected_version=str(data["expected_version"]),
            artifacts=list(data.get("artifacts", [])),
            context_payload=dict(data.get("context_payload", {})),
            envelope_id=str(data.get("envelope_id", "")),
            correlation_id=str(data.get("correlation_id", "")),
            created_at=str(data.get("created_at", "")),
            content_sha256=str(data.get("content_sha256", "")),
        )

    @classmethod
    def from_json(cls, raw: str) -> HandoffPackage:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise HandoffIntegrityError(
                [
                    AirlockViolation(
                        rule_id="INVALID_JSON",
                        field_path="",
                        category="integrity",
                        message=f"Malformed handoff package JSON: {exc}",
                        redacted_excerpt="<INVALID_JSON>",
                    )
                ]
            ) from exc
        if not isinstance(data, Mapping):
            raise HandoffIntegrityError(
                [
                    AirlockViolation(
                        rule_id="INVALID_PAYLOAD_TYPE",
                        field_path="",
                        category="integrity",
                        message="Handoff package JSON must be an object",
                        redacted_excerpt="<INVALID_PAYLOAD_TYPE>",
                    )
                ]
            )
        return cls.from_dict(data)


# Rule tuple: (rule_id, category, compiled_regex, message)
_SCAN_RULES: tuple[tuple[str, str, re.Pattern[str], str], ...] = (
    # Secrets / API keys / tokens
    ("SECRET_GHP", "secret", re.compile(r"\bghp_[A-Za-z0-9]{10,}"), "GitHub personal access token detected"),
    ("SECRET_GITHUB_PAT", "secret", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}"), "GitHub fine-grained PAT detected"),
    ("SECRET_GHO", "secret", re.compile(r"\bgho_[A-Za-z0-9]{10,}"), "GitHub OAuth token detected"),
    ("SECRET_GHU", "secret", re.compile(r"\bghu_[A-Za-z0-9]{10,}"), "GitHub user-to-server token detected"),
    ("SECRET_GHS", "secret", re.compile(r"\bghs_[A-Za-z0-9]{10,}"), "GitHub server-to-server token detected"),
    ("SECRET_SK", "secret", re.compile(r"\bsk-[A-Za-z0-9_-]{10,}"), "API secret key (sk-*) detected"),
    ("SECRET_AIZA", "secret", re.compile(r"\bAIza[0-9A-Za-z_-]{10,}"), "Google API key (AIza*) detected"),
    ("SECRET_AKIA", "secret", re.compile(r"\bAKIA[0-9A-Z]{12,}"), "AWS access key ID (AKIA*) detected"),
    ("SECRET_ASIA", "secret", re.compile(r"\bASIA[0-9A-Z]{12,}"), "AWS temporary access key ID (ASIA*) detected"),
    ("SECRET_PRIVATE_KEY", "secret", re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"), "Private key material detected"),
    ("SECRET_BEARER", "secret", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), "Bearer token detected"),
    (
        "SECRET_ASSIGNMENT",
        "secret",
        re.compile(
            r"\b(?:api_key|apikey|access_token|auth_token|token|secret|password|passwd)\s*[:=]\s*['\"]?[^\s'\";,]{4,}",
            re.IGNORECASE,
        ),
        "Sensitive credential assignment detected",
    ),
    # Machine-local absolute user paths & UNC paths
    (
        "LOCAL_PATH_WINDOWS_USERS",
        "local_path",
        re.compile(r"\b[A-Za-z]:[\\/]+Users[\\/]+[^\s'\"<>|]+", re.IGNORECASE),
        "Machine-local Windows user path detected",
    ),
    (
        "LOCAL_PATH_POSIX_USERS",
        "local_path",
        re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[^\s'\"<>|]+"),
        "Machine-local POSIX user path detected",
    ),
    (
        "LOCAL_PATH_UNC",
        "local_path",
        re.compile(r"\\\\[A-Za-z0-9._-]+\\[A-Za-z0-9$._-]+"),
        "UNC network path detected",
    ),
    # Forbidden internal / keystore / env paths
    (
        "AIRGAP_FOUNDER_HORCRUX",
        "airgap",
        re.compile(r"\.ops[\\/]+founder_horcrux", re.IGNORECASE),
        "Forbidden .ops/founder_horcrux reference detected",
    ),
    (
        "AIRGAP_KEYSTORE",
        "airgap",
        re.compile(r"\.ops[\\/]+keystore", re.IGNORECASE),
        "Forbidden .ops/keystore reference detected",
    ),
    (
        "AIRGAP_SSH_DIR",
        "airgap",
        re.compile(r"\.ssh[\\/]", re.IGNORECASE),
        "Forbidden .ssh/ path reference detected",
    ),
    (
        "AIRGAP_SSH_KEY",
        "airgap",
        re.compile(r"\bid_(?:rsa|ed25519)\b", re.IGNORECASE),
        "Forbidden SSH private key filename detected",
    ),
    (
        "AIRGAP_ENV_FILE",
        "airgap",
        re.compile(r"(?<![A-Za-z0-9_])\.env(?:\.(?:local|production|staging|development))?(?![A-Za-z0-9_])", re.IGNORECASE),
        "Forbidden .env secret file reference detected",
    ),
    (
        "AIRGAP_OPS_CAPTURES",
        "airgap",
        re.compile(
            r"(?:^|[\s'\"`\\/;,:=(\[])\.ops[\\/]+captures(?:[\\/]|$|[\s'\"`),;])",
            re.IGNORECASE,
        ),
        "Forbidden .ops/captures/ private capture path detected",
    ),
    (
        "AIRGAP_GH_CAPTURE",
        "airgap",
        re.compile(r"\.gh-capture\.(?:png|mp4)\b", re.IGNORECASE),
        "Forbidden local capture media (*.gh-capture.png/*.gh-capture.mp4) detected",
    ),
)

# Additional rules enforced whenever a payload targets public visibility.
_PUBLIC_SCAN_RULES: tuple[tuple[str, str, re.Pattern[str], str], ...] = (
    (
        "PUBLIC_AIRGAP_OPS_PATH",
        "airgap",
        re.compile(
            r"(?:^|[\s'\"`\\/;,:=(\[])\.ops(?:[\\/]|$|[\s'\"`),;])",
            re.IGNORECASE,
        ),
        "Internal .ops/ path forbidden in public handoff payload",
    ),
    (
        "PUBLIC_AIRGAP_INTERNAL_ONLY",
        "airgap",
        re.compile(r"\binternal[-_]?only\b", re.IGNORECASE),
        "Internal-only artifact reference forbidden in public handoff payload",
    ),
)

_HIGH_ENTROPY_ASSIGN_RE = re.compile(
    r"\b[A-Za-z_][A-Za-z0-9_]{2,}\s*[:=]\s*['\"]?([A-Za-z0-9+/=_-]{24,})['\"]?"
)


def _scan_string(
    value: str,
    field_path: str,
    violations: list[AirlockViolation],
    *,
    is_public_target: bool = False,
) -> None:
    if not value:
        return
    rules = _SCAN_RULES + _PUBLIC_SCAN_RULES if is_public_target else _SCAN_RULES
    for rule_id, category, pattern, message in rules:
        match = pattern.search(value)
        if match:
            violations.append(
                AirlockViolation(
                    rule_id=rule_id,
                    field_path=field_path,
                    category=category,
                    message=message,
                    redacted_excerpt=_redact_match(rule_id, match.group(0)),
                )
            )
    for he_match in _HIGH_ENTROPY_ASSIGN_RE.finditer(value):
        candidate = he_match.group(1)
        if _shannon_entropy(candidate) >= 4.0:
            violations.append(
                AirlockViolation(
                    rule_id="SECRET_HIGH_ENTROPY",
                    field_path=field_path,
                    category="secret",
                    message="High-entropy secret assignment detected",
                    redacted_excerpt="<REDACTED:SECRET_HIGH_ENTROPY>",
                )
            )
            break


def _scan_recursive(
    obj: Any,
    field_path: str,
    violations: list[AirlockViolation],
    *,
    is_public_target: bool = False,
) -> None:
    if isinstance(obj, str):
        _scan_string(obj, field_path, violations, is_public_target=is_public_target)
    elif dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        for f in dataclasses.fields(obj):
            sub_path = f"{field_path}.{f.name}" if field_path else f.name
            _scan_recursive(getattr(obj, f.name), sub_path, violations, is_public_target=is_public_target)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = str(k)
            key_path = f"{field_path}[key:{key_str}]" if field_path else f"[key:{key_str}]"
            if isinstance(k, str):
                _scan_string(k, key_path, violations, is_public_target=is_public_target)
            val_path = f"{field_path}.{key_str}" if field_path else key_str
            _scan_recursive(v, val_path, violations, is_public_target=is_public_target)
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _scan_recursive(item, f"{field_path}[{idx}]", violations, is_public_target=is_public_target)
    elif isinstance(obj, (set, frozenset)):
        for idx, item in enumerate(sorted(obj, key=str)):
            _scan_recursive(item, f"{field_path}{{{idx}}}", violations, is_public_target=is_public_target)


def scan_payload_for_airlock_violations(
    payload: Any,
    *,
    target_visibility: str | None = None,
) -> list[AirlockViolation]:
    """Recursively scan any payload for Bucket-A airlock violations."""
    violations: list[AirlockViolation] = []

    # Check private -> public airgap rule for envelope, package, or matching dict
    source_vis: str | None = None
    inferred_target_vis: str | None = None
    if isinstance(payload, (TaskHandoffEnvelope, HandoffPackage)):
        source_vis = payload.source_visibility
        inferred_target_vis = payload.target_visibility
    elif isinstance(payload, Mapping):
        sv = payload.get("source_visibility")
        tv = payload.get("target_visibility")
        if isinstance(sv, str):
            source_vis = sv
        if isinstance(tv, str):
            inferred_target_vis = tv

    effective_target_vis = target_visibility if target_visibility is not None else inferred_target_vis
    is_public_target = effective_target_vis == "public"

    _scan_recursive(payload, "", violations, is_public_target=is_public_target)

    if source_vis == "private" and effective_target_vis == "public":
        violations.append(
            AirlockViolation(
                rule_id="AIRGAP_PRIVATE_TO_PUBLIC",
                field_path="target_visibility",
                category="airgap",
                message="Private-to-public handoff blocked by Bucket-A airlock",
                redacted_excerpt="private->public",
            )
        )

    return violations


class BucketAAirlockScanner:
    """Fail-closed scanner for cross-project handoff envelopes, packages, and receipts."""

    def scan(self, payload: Any, *, target_visibility: str | None = None) -> list[AirlockViolation]:
        return scan_payload_for_airlock_violations(payload, target_visibility=target_visibility)

    def assert_clean(self, payload: Any, *, target_visibility: str | None = None) -> None:
        violations = self.scan(payload, target_visibility=target_visibility)
        if violations:
            raise BucketAAirlockError(violations)


def _atomic_write_json(target_path: Path, data: Mapping[str, Any]) -> None:
    """Atomically write JSON via a temp file in the same directory and ``os.replace``."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.stem}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _verify_envelope_integrity(envelope: TaskHandoffEnvelope, raw_data: Mapping[str, Any]) -> None:
    if envelope.schema_version != SCHEMA_VERSION:
        raise HandoffIntegrityError(
            [
                AirlockViolation(
                    rule_id="SCHEMA_VERSION_MISMATCH",
                    field_path="schema_version",
                    category="integrity",
                    message=f"Unsupported schema_version '{envelope.schema_version}' (expected '{SCHEMA_VERSION}')",
                    redacted_excerpt=envelope.schema_version,
                )
            ]
        )
    expected_digest = compute_canonical_sha256(raw_data)
    if not envelope.content_sha256 or envelope.content_sha256 != expected_digest:
        raise HandoffIntegrityError(
            [
                AirlockViolation(
                    rule_id="DIGEST_MISMATCH",
                    field_path="content_sha256",
                    category="integrity",
                    message="Canonical SHA-256 digest mismatch on handoff envelope",
                    redacted_excerpt="<DIGEST_MISMATCH>",
                )
            ]
        )


def _verify_receipt_integrity(
    receipt: HandoffReceipt,
    raw_data: Mapping[str, Any],
    expected_correlation_id: str | None = None,
) -> None:
    if receipt.schema_version != SCHEMA_VERSION:
        raise HandoffIntegrityError(
            [
                AirlockViolation(
                    rule_id="SCHEMA_VERSION_MISMATCH",
                    field_path="schema_version",
                    category="integrity",
                    message=f"Unsupported schema_version '{receipt.schema_version}' (expected '{SCHEMA_VERSION}')",
                    redacted_excerpt=receipt.schema_version,
                )
            ]
        )
    expected_digest = compute_canonical_sha256(raw_data)
    if not receipt.content_sha256 or receipt.content_sha256 != expected_digest:
        raise HandoffIntegrityError(
            [
                AirlockViolation(
                    rule_id="DIGEST_MISMATCH",
                    field_path="content_sha256",
                    category="integrity",
                    message="Canonical SHA-256 digest mismatch on handoff receipt",
                    redacted_excerpt="<DIGEST_MISMATCH>",
                )
            ]
        )
    if expected_correlation_id is not None and receipt.correlation_id != expected_correlation_id:
        raise HandoffIntegrityError(
            [
                AirlockViolation(
                    rule_id="CORRELATION_ID_MISMATCH",
                    field_path="correlation_id",
                    category="integrity",
                    message="Receipt correlation_id does not match expected value",
                    redacted_excerpt="<CORRELATION_ID_MISMATCH>",
                )
            ]
        )


def _verify_package_integrity(
    package: HandoffPackage,
    raw_data: Mapping[str, Any],
    *,
    expected_version: str | None = None,
    expected_release_tag: str | None = None,
) -> None:
    if package.schema_version != SCHEMA_VERSION:
        raise HandoffIntegrityError(
            [
                AirlockViolation(
                    rule_id="SCHEMA_VERSION_MISMATCH",
                    field_path="schema_version",
                    category="integrity",
                    message=f"Unsupported schema_version '{package.schema_version}' (expected '{SCHEMA_VERSION}')",
                    redacted_excerpt=package.schema_version,
                )
            ]
        )
    expected_digest = compute_canonical_sha256(raw_data)
    if not package.content_sha256 or package.content_sha256 != expected_digest:
        raise HandoffIntegrityError(
            [
                AirlockViolation(
                    rule_id="DIGEST_MISMATCH",
                    field_path="content_sha256",
                    category="integrity",
                    message="Canonical SHA-256 digest mismatch on handoff package",
                    redacted_excerpt="<DIGEST_MISMATCH>",
                )
            ]
        )
    if expected_version is not None and package.expected_version != expected_version:
        raise HandoffIntegrityError(
            [
                AirlockViolation(
                    rule_id="VERSION_MISMATCH",
                    field_path="expected_version",
                    category="integrity",
                    message=f"Package expected_version '{package.expected_version}' != '{expected_version}'",
                    redacted_excerpt="<VERSION_MISMATCH>",
                )
            ]
        )
    if expected_release_tag is not None and package.release_tag != expected_release_tag:
        raise HandoffIntegrityError(
            [
                AirlockViolation(
                    rule_id="RELEASE_TAG_MISMATCH",
                    field_path="release_tag",
                    category="integrity",
                    message=f"Package release_tag '{package.release_tag}' != '{expected_release_tag}'",
                    redacted_excerpt="<RELEASE_TAG_MISMATCH>",
                )
            ]
        )


def package_handoff(
    *,
    source_repo: str,
    target_repo: str,
    release_tag: str,
    expected_version: str,
    source_visibility: str = "private",
    target_visibility: str = "private",
    artifacts: Iterable[str] | None = None,
    context_payload: Mapping[str, Any] | None = None,
    package_id: str | None = None,
    envelope_id: str = "",
    correlation_id: str = "",
    output_path: str | Path | None = None,
    scanner: BucketAAirlockScanner | None = None,
) -> HandoffPackage:
    """Build, airlock-scan fail-closed, digest, and optionally persist a ``HandoffPackage``."""
    if source_visibility not in VALID_VISIBILITIES:
        raise ValueError(f"Invalid source_visibility: {source_visibility!r}")
    if target_visibility not in VALID_VISIBILITIES:
        raise ValueError(f"Invalid target_visibility: {target_visibility!r}")

    resolved_package_id = validate_safe_token(
        package_id or f"pkg-{uuid.uuid4().hex[:12]}",
        "package_id",
    )
    if envelope_id:
        validate_safe_token(envelope_id, "envelope_id")
    if correlation_id:
        validate_safe_token(correlation_id, "correlation_id")

    pkg = HandoffPackage(
        schema_version=SCHEMA_VERSION,
        package_id=resolved_package_id,
        source_repo=source_repo,
        source_visibility=source_visibility,
        target_repo=target_repo,
        target_visibility=target_visibility,
        release_tag=release_tag,
        expected_version=expected_version,
        artifacts=list(artifacts or ()),
        context_payload=dict(context_payload or {}),
        envelope_id=envelope_id,
        correlation_id=correlation_id,
    ).with_computed_digest()

    active_scanner = scanner or BucketAAirlockScanner()
    active_scanner.assert_clean(pkg, target_visibility=target_visibility)

    if output_path is not None:
        _atomic_write_json(Path(output_path), pkg.to_dict())
    return pkg


def verify_handoff_package(
    package_or_path: str | Path | HandoffPackage | Mapping[str, Any],
    *,
    expected_version: str | None = None,
    expected_release_tag: str | None = None,
    scanner: BucketAAirlockScanner | None = None,
) -> HandoffPackage:
    """Verify package schema, SHA-256 digest, version/tag expectations, and airlock cleanliness."""
    if isinstance(package_or_path, HandoffPackage):
        pkg = package_or_path
        raw_data: Mapping[str, Any] = pkg.to_dict()
    elif isinstance(package_or_path, Mapping):
        raw_data = package_or_path
        pkg = HandoffPackage.from_dict(raw_data)
    else:
        path = Path(package_or_path)
        try:
            raw_text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise HandoffIntegrityError(
                [
                    AirlockViolation(
                        rule_id="PACKAGE_UNREADABLE",
                        field_path="",
                        category="integrity",
                        message=f"Could not read handoff package: {exc}",
                        redacted_excerpt="<PACKAGE_UNREADABLE>",
                    )
                ]
            ) from exc
        pkg = HandoffPackage.from_json(raw_text)
        raw_data = json.loads(raw_text)

    _verify_package_integrity(
        pkg,
        raw_data,
        expected_version=expected_version,
        expected_release_tag=expected_release_tag,
    )
    active_scanner = scanner or BucketAAirlockScanner()
    active_scanner.assert_clean(pkg, target_visibility=pkg.target_visibility)
    return pkg


class CrossProjectHandoffRelay:
    """Atomic file-based relay for cross-project handoffs and receipts over Bucket-A airlock."""

    def __init__(self, scanner: BucketAAirlockScanner | None = None) -> None:
        self.scanner = scanner or BucketAAirlockScanner()

    def dispatch_handoff(
        self,
        *,
        source_repo: str,
        target_repo_path: str | Path,
        task_title: str,
        task_instructions: str,
        context_payload: dict[str, Any] | None = None,
        source_visibility: str = "private",
        target_visibility: str = "private",
        target_repo: str | None = None,
        handoff_id: str | None = None,
        correlation_id: str | None = None,
    ) -> TaskHandoffEnvelope:
        """Validate, scan fail-closed, digest, and atomically deliver a handoff envelope."""
        if source_visibility not in VALID_VISIBILITIES:
            raise ValueError(f"Invalid source_visibility: {source_visibility!r}")
        if target_visibility not in VALID_VISIBILITIES:
            raise ValueError(f"Invalid target_visibility: {target_visibility!r}")

        target_path = Path(target_repo_path)
        resolved_handoff_id = validate_safe_token(
            handoff_id or f"handoff-{uuid.uuid4().hex[:12]}",
            "handoff_id",
        )
        resolved_correlation_id = validate_safe_token(
            correlation_id or f"corr-{uuid.uuid4().hex[:12]}",
            "correlation_id",
        )
        resolved_target_repo = target_repo if target_repo is not None else target_path.name

        envelope = TaskHandoffEnvelope(
            schema_version=SCHEMA_VERSION,
            handoff_id=resolved_handoff_id,
            correlation_id=resolved_correlation_id,
            source_repo=source_repo,
            source_visibility=source_visibility,
            target_repo=resolved_target_repo,
            target_visibility=target_visibility,
            task_title=task_title,
            task_instructions=task_instructions,
            context_payload=dict(context_payload or {}),
        ).with_computed_digest()

        # Fail-closed: scan BEFORE creating any directories or writing any bytes.
        self.scanner.assert_clean(envelope)

        inbox_file = target_path / INBOX_REL / f"{envelope.handoff_id}.json"
        _atomic_write_json(inbox_file, envelope.to_dict())
        return envelope

    def poll_inbox(self, repo_path: str | Path) -> list[TaskHandoffEnvelope]:
        """Read all inbox envelopes without archiving them."""
        return self.consume_inbox(repo_path, verify_integrity=True, archive_processed=False)

    def consume_inbox(
        self,
        repo_path: str | Path,
        *,
        verify_integrity: bool = True,
        archive_processed: bool = True,
    ) -> list[TaskHandoffEnvelope]:
        """Read, verify integrity, airlock-scan, and optionally archive inbox envelopes."""
        root = Path(repo_path)
        inbox_dir = root / INBOX_REL
        if not inbox_dir.is_dir():
            return []

        envelopes: list[TaskHandoffEnvelope] = []
        for entry in sorted(inbox_dir.glob("*.json")):
            raw_data = json.loads(entry.read_text(encoding="utf-8"))
            envelope = TaskHandoffEnvelope.from_dict(raw_data)
            validate_safe_token(envelope.handoff_id, "handoff_id")
            if verify_integrity:
                _verify_envelope_integrity(envelope, raw_data)
            self.scanner.assert_clean(envelope)
            envelopes.append(envelope)

            if archive_processed:
                processed_dir = root / PROCESSED_REL
                processed_dir.mkdir(parents=True, exist_ok=True)
                os.replace(entry, processed_dir / f"{envelope.handoff_id}.json")

        return envelopes

    def acknowledge_receipt(
        self,
        *,
        source_repo_path: str | Path,
        envelope: TaskHandoffEnvelope,
        status: str,
        summary: str,
        artifacts: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        receipt_id: str | None = None,
    ) -> HandoffReceipt:
        """Validate, scan fail-closed, digest, and atomically deliver a receipt to source repo."""
        if status not in VALID_RECEIPT_STATUSES:
            raise ValueError(f"Invalid receipt status: {status!r}")

        resolved_receipt_id = validate_safe_token(
            receipt_id or f"receipt-{uuid.uuid4().hex[:12]}",
            "receipt_id",
        )
        validate_safe_token(envelope.handoff_id, "handoff_id")
        validate_safe_token(envelope.correlation_id, "correlation_id")

        receipt = HandoffReceipt(
            schema_version=SCHEMA_VERSION,
            receipt_id=resolved_receipt_id,
            handoff_id=envelope.handoff_id,
            correlation_id=envelope.correlation_id,
            source_repo=envelope.source_repo,
            target_repo=envelope.target_repo,
            status=status,
            summary=summary,
            artifacts=list(artifacts or []),
            metadata=dict(metadata or {}),
        ).with_computed_digest()

        # Fail-closed: scan BEFORE creating any directories or writing any bytes.
        self.scanner.assert_clean(receipt)

        receipt_file = Path(source_repo_path) / RECEIPTS_REL / f"{receipt.receipt_id}.json"
        _atomic_write_json(receipt_file, receipt.to_dict())
        return receipt

    def verify_receipt(
        self,
        receipt_path_or_obj: str | Path | HandoffReceipt | Mapping[str, Any],
        expected_correlation_id: str | None = None,
    ) -> HandoffReceipt:
        """Verify receipt schema version, SHA-256 digest, correlation ID, and airlock cleanliness."""
        if isinstance(receipt_path_or_obj, HandoffReceipt):
            receipt = receipt_path_or_obj
            raw_data: Mapping[str, Any] = receipt.to_dict()
        elif isinstance(receipt_path_or_obj, Mapping):
            raw_data = receipt_path_or_obj
            receipt = HandoffReceipt.from_dict(raw_data)
        else:
            path = Path(receipt_path_or_obj)
            raw_data = json.loads(path.read_text(encoding="utf-8"))
            receipt = HandoffReceipt.from_dict(raw_data)

        _verify_receipt_integrity(receipt, raw_data, expected_correlation_id=expected_correlation_id)
        self.scanner.assert_clean(receipt)
        return receipt

    def package_handoff(
        self,
        *,
        source_repo: str,
        target_repo: str,
        release_tag: str,
        expected_version: str,
        source_visibility: str = "private",
        target_visibility: str = "private",
        artifacts: Iterable[str] | None = None,
        context_payload: Mapping[str, Any] | None = None,
        package_id: str | None = None,
        envelope_id: str = "",
        correlation_id: str = "",
        output_path: str | Path | None = None,
    ) -> HandoffPackage:
        """Build, airlock-scan fail-closed, digest, and optionally persist a ``HandoffPackage``."""
        return package_handoff(
            source_repo=source_repo,
            target_repo=target_repo,
            release_tag=release_tag,
            expected_version=expected_version,
            source_visibility=source_visibility,
            target_visibility=target_visibility,
            artifacts=artifacts,
            context_payload=context_payload,
            package_id=package_id,
            envelope_id=envelope_id,
            correlation_id=correlation_id,
            output_path=output_path,
            scanner=self.scanner,
        )

    def verify_handoff_package(
        self,
        package_or_path: str | Path | HandoffPackage | Mapping[str, Any],
        *,
        expected_version: str | None = None,
        expected_release_tag: str | None = None,
    ) -> HandoffPackage:
        """Verify package integrity and airlock cleanliness using this relay's scanner."""
        return verify_handoff_package(
            package_or_path,
            expected_version=expected_version,
            expected_release_tag=expected_release_tag,
            scanner=self.scanner,
        )
