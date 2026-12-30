"""Core types, constants, and exceptions for Cross-Project Epistemic Memory Federation v2."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "2.0"
VALID_KINDS: tuple[str, ...] = ("scar", "tablet", "lesson", "smartscript")
DEFAULT_HUB_DIR = Path.home() / ".fractalpus" / "federation"
HUB_DIR_ENV = "FRACTALPUS_FEDERATION_HUB_DIR"
AIRGAP_ENV = "FRACTALPUS_AIRGAP_MODE"


class FederationV2Error(Exception):
    """Base exception for federation v2 errors."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": type(self).__name__,
            "message": str(self),
        }


class AirgapBlockedError(FederationV2Error):
    """Raised when a federation operation is blocked by airgap mode."""

    def __init__(self, operation: str, source: str, message: str | None = None) -> None:
        self.operation = str(operation)
        self.source = str(source)
        super().__init__(
            message or f"Federation operation '{self.operation}' blocked by airgap mode (source={self.source})."
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": type(self).__name__,
            "message": str(self),
            "operation": self.operation,
            "source": self.source,
        }


class ConsentRequiredError(FederationV2Error):
    """Raised when a repository has not opted into federation."""

    def __init__(self, operation: str, repo_path: str | Path, message: str | None = None) -> None:
        self.operation = str(operation)
        self.repo_path = str(repo_path)
        super().__init__(
            message
            or f"Repository has not opted into federation for operation '{self.operation}'. "
            "Pass --opt-in or call opt_in_federation()."
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": type(self).__name__,
            "message": str(self),
            "operation": self.operation,
            "repo_path": self.repo_path,
        }


@dataclass(frozen=True)
class SanitizerViolation:
    """Single Bucket-A airlock violation (never contains raw secret or PII values)."""

    code: str
    field_path: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "field_path": self.field_path,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SanitizerReport:
    """Result of scanning an item through the Bucket-A sanitizer."""

    passed: bool
    violations: tuple[SanitizerViolation, ...]
    scanned_fields: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "violations": [v.to_dict() for v in self.violations],
            "scanned_fields": self.scanned_fields,
        }


class BucketAViolationError(FederationV2Error):
    """Raised when a federated item violates Bucket-A airlock rules."""

    def __init__(
        self,
        report: SanitizerReport,
        *,
        stage: str = "publish",
        message: str | None = None,
    ) -> None:
        self.report = report
        self.violations: tuple[SanitizerViolation, ...] = report.violations
        self.stage = str(stage)
        codes = sorted({v.code for v in self.violations})
        super().__init__(
            message
            or f"Bucket-A sanitizer rejected item at stage='{self.stage}' "
            f"with {len(self.violations)} violation(s): {', '.join(codes)}."
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": type(self).__name__,
            "message": str(self),
            "stage": self.stage,
            "report": self.report.to_dict(),
            "violations": [v.to_dict() for v in self.violations],
        }


class IntegrityError(FederationV2Error):
    """Raised when a federated item fails schema, receipt, or content-hash integrity checks."""


@dataclass(frozen=True)
class FederatedItem:
    """Bucket-A sanitized epistemic memory item stored in the local hub."""

    schema_version: str
    item_id: str
    kind: str
    title: str
    payload: dict[str, Any]
    source_repo_hash: str
    content_hash: str
    verified_receipt: dict[str, Any]
    published_at: str
    expiry: str
    tags: tuple[str, ...] = field(default_factory=tuple)

    def unsigned_body(self) -> dict[str, Any]:
        """Return canonical unsigned dictionary used to compute ``content_hash``."""
        return {
            "schema_version": self.schema_version,
            "item_id": self.item_id,
            "kind": self.kind,
            "title": self.title,
            "payload": self.payload,
            "source_repo_hash": self.source_repo_hash,
            "verified_receipt": self.verified_receipt,
            "published_at": self.published_at,
            "expiry": self.expiry,
            "tags": list(self.tags),
        }

    def to_dict(self) -> dict[str, Any]:
        body = self.unsigned_body()
        body["content_hash"] = self.content_hash
        return body

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FederatedItem:
        if not isinstance(data, dict):
            raise IntegrityError("Federated item must be a JSON object.")
        required = (
            "schema_version",
            "item_id",
            "kind",
            "title",
            "payload",
            "source_repo_hash",
            "content_hash",
            "verified_receipt",
            "published_at",
            "expiry",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise IntegrityError(f"Federated item missing required fields: {', '.join(missing)}.")
        tags_raw = data.get("tags", ())
        if isinstance(tags_raw, (list, tuple)):
            tags = tuple(str(t) for t in tags_raw)
        else:
            raise IntegrityError("Federated item field 'tags' must be a list of strings.")
        if not isinstance(data["payload"], dict):
            raise IntegrityError("Federated item field 'payload' must be a JSON object.")
        if not isinstance(data["verified_receipt"], dict) or not data["verified_receipt"]:
            raise IntegrityError("Federated item field 'verified_receipt' must be a non-empty JSON object.")
        return cls(
            schema_version=str(data["schema_version"]),
            item_id=str(data["item_id"]),
            kind=str(data["kind"]),
            title=str(data["title"]),
            payload=data["payload"],
            source_repo_hash=str(data["source_repo_hash"]),
            content_hash=str(data["content_hash"]),
            verified_receipt=data["verified_receipt"],
            published_at=str(data["published_at"]),
            expiry=str(data["expiry"]),
            tags=tags,
        )


@dataclass(frozen=True)
class PublishReceipt:
    """Receipt returned after successfully publishing an item to the hub."""

    ok: bool
    item_id: str
    content_hash: str
    source_repo_hash: str
    kind: str
    published_at: str
    expiry: str
    hub_path: str
    receipt_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "item_id": self.item_id,
            "content_hash": self.content_hash,
            "source_repo_hash": self.source_repo_hash,
            "kind": self.kind,
            "published_at": self.published_at,
            "expiry": self.expiry,
            "hub_path": self.hub_path,
            "receipt_id": self.receipt_id,
        }


@dataclass(frozen=True)
class PullReport:
    """Report returned after pulling items from the hub into a local repo."""

    ok: bool
    imported: list[dict[str, Any]]
    skipped_duplicate: list[dict[str, Any]]
    excluded_expired: list[dict[str, Any]]
    rejected_violations: list[dict[str, Any]]
    rejected_integrity: list[dict[str, Any]]
    total_scanned: int
    imported_items: list[dict[str, Any]]
    receipt_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "imported": self.imported,
            "skipped_duplicate": self.skipped_duplicate,
            "excluded_expired": self.excluded_expired,
            "rejected_violations": self.rejected_violations,
            "rejected_integrity": self.rejected_integrity,
            "total_scanned": self.total_scanned,
            "imported_items": self.imported_items,
            "receipt_id": self.receipt_id,
        }


@dataclass(frozen=True)
class HubStatus:
    """Status summary for the local federation hub."""

    ok: bool
    hub_dir: str
    airgap_mode: bool
    airgap_source: str
    total_items: int
    active_items: int
    expired_items: int
    by_kind: dict[str, int]
    pruned_expired: int
    local_imported_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "hub_dir": self.hub_dir,
            "airgap_mode": self.airgap_mode,
            "airgap_source": self.airgap_source,
            "total_items": self.total_items,
            "active_items": self.active_items,
            "expired_items": self.expired_items,
            "by_kind": dict(self.by_kind),
            "pruned_expired": self.pruned_expired,
            "local_imported_count": self.local_imported_count,
        }


__all__ = [
    "AIRGAP_ENV",
    "DEFAULT_HUB_DIR",
    "HUB_DIR_ENV",
    "SCHEMA_VERSION",
    "VALID_KINDS",
    "AirgapBlockedError",
    "BucketAViolationError",
    "ConsentRequiredError",
    "FederatedItem",
    "FederationV2Error",
    "HubStatus",
    "IntegrityError",
    "PublishReceipt",
    "PullReport",
    "SanitizerReport",
    "SanitizerViolation",
]
