"""Cross-Repo Tenant Isolation & Redaction Guard for Federation v2.

Enforces fail-closed tenant boundary checks and deep recursive redaction/sanitization
across publish and pull flows without ever echoing raw secrets, paths, or private
tenant identifiers in receipts or exception messages.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from fractalpus.federation_v2.sanitizer import (
    collect_auto_forbidden_identifiers,
    sanitize_item,
)
from fractalpus.federation_v2.types import (
    BucketAViolationError,
    SanitizerReport,
    SanitizerViolation,
)

_HEX64_CHARS = frozenset("0123456789abcdef")

_FORBIDDEN_TENANT_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "tenant_id",
        "repo_path",
        "workspace_path",
        "local_repo",
        "source_repo_path",
    }
)


def _is_valid_hex64(value: Any) -> bool:
    """Return True if ``value`` is a 64-character lowercase hex SHA-256 digest."""
    return (
        isinstance(value, str)
        and len(value) == 64
        and set(value).issubset(_HEX64_CHARS)
    )


def _normalize_item(obj: Any) -> Any:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    return obj


def _has_non_empty_value(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set, frozenset)):
        return len(value) > 0
    return True


@dataclasses.dataclass(frozen=True)
class TenantIsolationViolation:
    """Single tenant isolation violation (never contains raw secret/path values)."""

    code: str
    field_path: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "field_path": self.field_path,
            "detail": self.detail,
        }


@dataclasses.dataclass(frozen=True)
class TenantIsolationReceipt:
    """Structured deterministic receipt produced by tenant isolation evaluation."""

    passed: bool
    stage: str
    source_tenant_hash: str | None
    target_tenant_hash: str | None
    violations: tuple[TenantIsolationViolation, ...]
    scanned_fields: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "stage": self.stage,
            "source_tenant_hash": self.source_tenant_hash,
            "target_tenant_hash": self.target_tenant_hash,
            "violations": [v.to_dict() for v in self.violations],
            "scanned_fields": self.scanned_fields,
        }


class TenantIsolationViolationError(BucketAViolationError):
    """Raised when an item violates cross-repo tenant isolation invariants.

    Subclasses ``BucketAViolationError`` so existing callers catching Bucket-A
    airlock rejections remain 100% compatible.
    """

    def __init__(
        self,
        receipt: TenantIsolationReceipt,
        *,
        message: str | None = None,
    ) -> None:
        self.receipt = receipt
        sanitizer_violations = tuple(
            SanitizerViolation(
                code=v.code,
                field_path=v.field_path,
                detail=v.detail,
            )
            for v in receipt.violations
        )
        report = SanitizerReport(
            passed=receipt.passed,
            violations=sanitizer_violations,
            scanned_fields=receipt.scanned_fields,
        )
        codes = sorted({v.code for v in receipt.violations})
        super().__init__(
            report,
            stage=receipt.stage,
            message=message
            or f"Tenant isolation guard rejected item at stage='{receipt.stage}' "
            f"with {len(receipt.violations)} violation(s): {', '.join(codes)}.",
        )

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data["receipt"] = self.receipt.to_dict()
        return data


def _scan_forbidden_tenant_keys(
    node: Any,
    path: str,
    violations: list[TenantIsolationViolation],
) -> None:
    if isinstance(node, Mapping):
        for raw_k, raw_v in node.items():
            key_str = str(raw_k)
            child_path = f"{path}.{key_str}" if path else key_str
            key_norm = re.sub(r"[^a-z0-9]+", "_", key_str.lower()).strip("_")
            if key_norm in _FORBIDDEN_TENANT_METADATA_KEYS and _has_non_empty_value(raw_v):
                violations.append(
                    TenantIsolationViolation(
                        code="cross_tenant_metadata_leak",
                        field_path=child_path,
                        detail="Raw tenant or local repository metadata field is forbidden across repo boundaries.",
                    )
                )
            _scan_forbidden_tenant_keys(raw_v, child_path, violations)
        return
    if isinstance(node, (list, tuple, set, frozenset)):
        for idx, elem in enumerate(node):
            _scan_forbidden_tenant_keys(elem, f"{path}[{idx}]", violations)


def _merge_forbidden_identifiers(
    forbidden_identifiers: Iterable[str],
    source_repo_path: str | Path | None,
    target_repo_path: str | Path | None,
) -> list[str]:
    raw_terms: list[str] = [
        str(term).strip() for term in forbidden_identifiers if str(term).strip()
    ]
    if source_repo_path is not None:
        raw_terms.extend(collect_auto_forbidden_identifiers(source_repo_path))
    if target_repo_path is not None:
        raw_terms.extend(collect_auto_forbidden_identifiers(target_repo_path))
    deduped: list[str] = []
    seen: set[str] = set()
    for term in raw_terms:
        low = term.lower()
        if low in seen:
            continue
        seen.add(low)
        deduped.append(term)
    return deduped


def evaluate_tenant_isolation(
    item: Any,
    *,
    stage: str = "publish",
    source_repo_hash: str | None = None,
    target_repo_hash: str | None = None,
    expected_source_repo_hash: str | None = None,
    forbidden_identifiers: Iterable[str] = (),
    source_repo_path: str | Path | None = None,
    target_repo_path: str | Path | None = None,
    allowed_tenant_hashes: Iterable[str] | None = None,
) -> TenantIsolationReceipt:
    """Evaluate an item against cross-repo tenant isolation and redaction invariants."""
    normalized = _normalize_item(item)
    violations: list[TenantIsolationViolation] = []

    item_source_hash: str | None = None
    if isinstance(normalized, Mapping) and "source_repo_hash" in normalized:
        raw_src = normalized.get("source_repo_hash")
        item_source_hash = raw_src if isinstance(raw_src, str) else str(raw_src)

    effective_source_hash = (
        source_repo_hash if source_repo_hash is not None else item_source_hash
    )

    if expected_source_repo_hash is not None and not _is_valid_hex64(expected_source_repo_hash):
        violations.append(
            TenantIsolationViolation(
                code="invalid_expected_tenant_hash",
                field_path="expected_source_repo_hash",
                detail="Expected source tenant hash must be a 64-character lowercase SHA-256 hex digest.",
            )
        )

    if effective_source_hash is not None or expected_source_repo_hash is not None:
        if not _is_valid_hex64(effective_source_hash):
            violations.append(
                TenantIsolationViolation(
                    code="invalid_tenant_hash",
                    field_path="source_repo_hash",
                    detail="Source tenant hash must be a 64-character lowercase SHA-256 hex digest.",
                )
            )
        elif (
            expected_source_repo_hash is not None
            and _is_valid_hex64(expected_source_repo_hash)
            and effective_source_hash != expected_source_repo_hash
        ):
            violations.append(
                TenantIsolationViolation(
                    code="forged_tenant_hash",
                    field_path="source_repo_hash",
                    detail="Source tenant hash does not match expected repository hash.",
                )
            )

    if target_repo_hash is not None and not _is_valid_hex64(target_repo_hash):
        violations.append(
            TenantIsolationViolation(
                code="invalid_target_tenant_hash",
                field_path="target_repo_hash",
                detail="Target tenant hash must be a 64-character lowercase SHA-256 hex digest.",
            )
        )

    if allowed_tenant_hashes is not None:
        allowed_set = {
            str(h).strip() for h in allowed_tenant_hashes if _is_valid_hex64(str(h).strip())
        }
        if not _is_valid_hex64(effective_source_hash) or effective_source_hash not in allowed_set:
            violations.append(
                TenantIsolationViolation(
                    code="tenant_not_allowed",
                    field_path="source_repo_hash",
                    detail="Source tenant hash is not in the allowed cross-repo tenant set.",
                )
            )

    _scan_forbidden_tenant_keys(normalized, "", violations)

    merged_forbidden = _merge_forbidden_identifiers(
        forbidden_identifiers,
        source_repo_path,
        target_repo_path,
    )
    sanitizer_report = sanitize_item(
        normalized,
        forbidden_identifiers=merged_forbidden,
        source_repo_path=source_repo_path if source_repo_path is not None else target_repo_path,
    )
    for sv in sanitizer_report.violations:
        violations.append(
            TenantIsolationViolation(
                code=sv.code,
                field_path=sv.field_path,
                detail=sv.detail,
            )
        )

    receipt_source_hash = effective_source_hash if _is_valid_hex64(effective_source_hash) else None
    receipt_target_hash = target_repo_hash if _is_valid_hex64(target_repo_hash) else None

    return TenantIsolationReceipt(
        passed=len(violations) == 0,
        stage=str(stage),
        source_tenant_hash=receipt_source_hash,
        target_tenant_hash=receipt_target_hash,
        violations=tuple(violations),
        scanned_fields=sanitizer_report.scanned_fields,
    )


def assert_tenant_isolated(
    item: Any,
    *,
    stage: str = "publish",
    source_repo_hash: str | None = None,
    target_repo_hash: str | None = None,
    expected_source_repo_hash: str | None = None,
    forbidden_identifiers: Iterable[str] = (),
    source_repo_path: str | Path | None = None,
    target_repo_path: str | Path | None = None,
    allowed_tenant_hashes: Iterable[str] | None = None,
) -> TenantIsolationReceipt:
    """Fail-closed guard: raises ``TenantIsolationViolationError`` on any violation."""
    receipt = evaluate_tenant_isolation(
        item,
        stage=stage,
        source_repo_hash=source_repo_hash,
        target_repo_hash=target_repo_hash,
        expected_source_repo_hash=expected_source_repo_hash,
        forbidden_identifiers=forbidden_identifiers,
        source_repo_path=source_repo_path,
        target_repo_path=target_repo_path,
        allowed_tenant_hashes=allowed_tenant_hashes,
    )
    if not receipt.passed:
        raise TenantIsolationViolationError(receipt)
    return receipt


__all__ = [
    "TenantIsolationReceipt",
    "TenantIsolationViolation",
    "TenantIsolationViolationError",
    "assert_tenant_isolated",
    "evaluate_tenant_isolation",
]
