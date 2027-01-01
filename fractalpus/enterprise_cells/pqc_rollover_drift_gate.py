"""Continuous PQC Key-Rollover & CBOM Drift Gate (EM-2 / #8780).

Pure Python 3.10+ standard library implementation providing:
- Recursive CNSA 2.0 / PQC manifest and CBOM drift auditing
- Fail-closed detection of deprecated classical cryptography re-introduction
  (``ed25519``, ``p-256``, ``ecdsa-p256``, ``ecdsa_p256``, ``sha1``, ``sha-1``,
  ``md5``, ``rsa-1024``, ``rsa-2048``) with boundary-safe matching so approved
  primitives (``sha-384``, ``ML-DSA-87``, ``SLH-DSA``) never trigger false positives
- Key-rotation epoch freshness enforcement (expired, overdue, not-yet-valid, invalid ISO)
- Atomic drift receipt persistence via :mod:`fractalpus.fs_atomic`
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.enterprise_cells.pqc_key_lifecycle_auditor import (
    KeyLifecycleAuditReport,
    PQCKeyRecord,
    audit_pqc_key_lifecycle,
)
from fractalpus.fs_atomic import atomic_write_json

PQC_DRIFT_SCHEMA_VERSION = "fractalpus.pqc.rollover_drift.v1"

DEFAULT_APPROVED_PQC_PRIMITIVES: tuple[str, ...] = (
    "ml-dsa-87",
    "slh-dsa",
    "sha-384",
)

DEFAULT_DEPRECATED_ALGORITHMS: tuple[str, ...] = (
    "ed25519",
    "p-256",
    "ecdsa-p256",
    "ecdsa_p256",
    "sha1",
    "sha-1",
    "md5",
    "rsa-1024",
    "rsa-2048",
)

_EPOCH_CONTAINER_KEYS: frozenset[str] = frozenset({"key_epochs", "rotation_epochs"})
_KEY_ID_FIELDS: tuple[str, ...] = ("key_id", "signer", "kid", "id")

__all__ = [
    "DEFAULT_APPROVED_PQC_PRIMITIVES",
    "DEFAULT_DEPRECATED_ALGORITHMS",
    "PQC_DRIFT_SCHEMA_VERSION",
    "PqcDriftReport",
    "PqcRolloverPolicy",
    "audit_pqc_key_schedule",
    "audit_pqc_rollover_drift",
    "persist_pqc_drift_receipt",
]


def audit_pqc_key_schedule(
    records: Sequence[PQCKeyRecord | Mapping[str, Any]],
    *,
    now: datetime | None = None,
    require_digest: bool = True,
    receipt_path: Path | str | None = None,
) -> KeyLifecycleAuditReport:
    """Delegate PQC key lifecycle schedule auditing to :func:`audit_pqc_key_lifecycle`."""
    return audit_pqc_key_lifecycle(
        records,
        now=now,
        require_digest=require_digest,
        receipt_path=receipt_path,
    )


@dataclass(frozen=True)
class PqcRolloverPolicy:
    """Policy governing continuous PQC key-rollover and CBOM drift checks."""

    approved_primitives: tuple[str, ...] = DEFAULT_APPROVED_PQC_PRIMITIVES
    deprecated_algorithms: tuple[str, ...] = DEFAULT_DEPRECATED_ALGORITHMS
    require_approved_pqc: bool = False
    enforce_key_epochs: bool = True
    receipt_path: Path | None = None


@dataclass(frozen=True)
class PqcDriftReport:
    """Immutable audit receipt produced by :func:`audit_pqc_rollover_drift`."""

    schema_version: str
    passed: bool
    drift_findings: list[str]
    deprecated_hits: list[str]
    expired_keys: list[str]
    missing_required_pqc: list[str]
    approved_primitives: list[str]
    checked_at: str
    summary: str
    receipt_sha256: str
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "drift_findings": list(self.drift_findings),
            "deprecated_hits": list(self.deprecated_hits),
            "expired_keys": list(self.expired_keys),
            "missing_required_pqc": list(self.missing_required_pqc),
            "approved_primitives": list(self.approved_primitives),
            "checked_at": self.checked_at,
            "summary": self.summary,
            "receipt_sha256": self.receipt_sha256,
            "receipt_path": self.receipt_path,
        }


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso_datetime(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _compile_algorithm_patterns(algorithms: tuple[str, ...]) -> list[tuple[str, re.Pattern[str]]]:
    patterns: list[tuple[str, re.Pattern[str]]] = []
    for raw_alg in algorithms:
        norm = raw_alg.strip().lower()
        if not norm:
            continue
        pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(norm)}(?![A-Za-z0-9])", re.IGNORECASE)
        patterns.append((norm, pattern))
    return patterns


def _compute_receipt_sha256(core_payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(core_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(canonical).hexdigest()


def _derive_key_label(node: Mapping[str, Any], fallback: str) -> str:
    for field in _KEY_ID_FIELDS:
        raw = node.get(field)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return fallback


def _audit_epoch_mapping(
    epoch: Mapping[str, Any],
    *,
    key_label: str,
    current: datetime,
    findings: list[str],
    expired_keys: list[str],
) -> None:
    """Validate epoch timestamp fields on a single key-rotation mapping."""
    nb_raw = epoch.get("not_before")
    if nb_raw is not None:
        if not isinstance(nb_raw, str) or not nb_raw.strip():
            findings.append(f"key_epoch_invalid:{key_label}")
        else:
            try:
                nb_dt = _parse_iso_datetime(nb_raw)
            except ValueError:
                findings.append(f"key_epoch_invalid:{key_label}")
            else:
                if current < nb_dt:
                    findings.append(f"key_epoch_not_yet_valid:{key_label}")

    for field_name, code_prefix in (
        ("not_after", "key_epoch_expired"),
        ("expires_at", "key_epoch_expired"),
        ("next_rotation_at", "key_epoch_overdue"),
    ):
        raw_val = epoch.get(field_name)
        if raw_val is None:
            continue
        if not isinstance(raw_val, str) or not raw_val.strip():
            findings.append(f"key_epoch_invalid:{key_label}")
            continue
        try:
            dt_val = _parse_iso_datetime(raw_val)
        except ValueError:
            findings.append(f"key_epoch_invalid:{key_label}")
            continue
        if current > dt_val:
            findings.append(f"{code_prefix}:{key_label}")
            if key_label not in expired_keys:
                expired_keys.append(key_label)


def _scan_text_for_algorithms(
    text: str,
    path: str,
    deprecated_patterns: list[tuple[str, re.Pattern[str]]],
    approved_patterns: list[tuple[str, re.Pattern[str]]],
    deprecated_hits: list[str],
    found_approved: set[str],
    findings: list[str],
) -> None:
    for alg_name, pattern in approved_patterns:
        if pattern.search(text):
            found_approved.add(alg_name)
    for alg_name, pattern in deprecated_patterns:
        if pattern.search(text):
            code = f"deprecated_crypto:{alg_name}:{path}"
            if code not in deprecated_hits:
                deprecated_hits.append(code)
            if code not in findings:
                findings.append(code)


def _walk_node(
    node: Any,
    *,
    path: str,
    current: datetime,
    enforce_key_epochs: bool,
    deprecated_patterns: list[tuple[str, re.Pattern[str]]],
    approved_patterns: list[tuple[str, re.Pattern[str]]],
    deprecated_hits: list[str],
    expired_keys: list[str],
    found_approved: set[str],
    findings: list[str],
    audited_epoch_ids: set[int],
    parent_key_label: str | None = None,
) -> None:
    if isinstance(node, str):
        _scan_text_for_algorithms(
            node,
            path,
            deprecated_patterns,
            approved_patterns,
            deprecated_hits,
            found_approved,
            findings,
        )
        return

    if isinstance(node, Mapping):
        node_key_label = _derive_key_label(node, parent_key_label or path or "manifest")
        if (
            enforce_key_epochs
            and id(node) not in audited_epoch_ids
            and any(k in node for k in ("not_before", "not_after", "expires_at", "next_rotation_at"))
        ):
            audited_epoch_ids.add(id(node))
            _audit_epoch_mapping(
                node,
                key_label=node_key_label,
                current=current,
                findings=findings,
                expired_keys=expired_keys,
            )

        for raw_key, value in node.items():
            key_str = str(raw_key)
            child_path = f"{path}.{key_str}" if path else key_str
            _scan_text_for_algorithms(
                key_str,
                child_path,
                deprecated_patterns,
                approved_patterns,
                deprecated_hits,
                found_approved,
                findings,
            )

            if enforce_key_epochs and key_str in _EPOCH_CONTAINER_KEYS:
                if not isinstance(value, Mapping):
                    findings.append(f"key_epoch_invalid:{child_path}")
                    continue
                for epoch_key, epoch_val in value.items():
                    epoch_label = str(epoch_key).strip() or child_path
                    epoch_path = f"{child_path}.{epoch_label}"
                    _scan_text_for_algorithms(
                        epoch_label,
                        epoch_path,
                        deprecated_patterns,
                        approved_patterns,
                        deprecated_hits,
                        found_approved,
                        findings,
                    )
                    if not isinstance(epoch_val, Mapping):
                        findings.append(f"key_epoch_invalid:{epoch_label}")
                        continue
                    audited_epoch_ids.add(id(epoch_val))
                    _audit_epoch_mapping(
                        epoch_val,
                        key_label=epoch_label,
                        current=current,
                        findings=findings,
                        expired_keys=expired_keys,
                    )
                    _walk_node(
                        epoch_val,
                        path=epoch_path,
                        current=current,
                        enforce_key_epochs=enforce_key_epochs,
                        deprecated_patterns=deprecated_patterns,
                        approved_patterns=approved_patterns,
                        deprecated_hits=deprecated_hits,
                        expired_keys=expired_keys,
                        found_approved=found_approved,
                        findings=findings,
                        audited_epoch_ids=audited_epoch_ids,
                        parent_key_label=epoch_label,
                    )
                continue

            if enforce_key_epochs and key_str == "key_epoch":
                if not isinstance(value, Mapping):
                    findings.append(f"key_epoch_invalid:{node_key_label}")
                    continue
                audited_epoch_ids.add(id(value))
                _audit_epoch_mapping(
                    value,
                    key_label=node_key_label,
                    current=current,
                    findings=findings,
                    expired_keys=expired_keys,
                )

            _walk_node(
                value,
                path=child_path,
                current=current,
                enforce_key_epochs=enforce_key_epochs,
                deprecated_patterns=deprecated_patterns,
                approved_patterns=approved_patterns,
                deprecated_hits=deprecated_hits,
                expired_keys=expired_keys,
                found_approved=found_approved,
                findings=findings,
                audited_epoch_ids=audited_epoch_ids,
                parent_key_label=node_key_label,
            )
        return

    if isinstance(node, (list, tuple, set, frozenset)):
        items = sorted(node, key=repr) if isinstance(node, (set, frozenset)) else node
        for idx, item in enumerate(items):
            item_path = f"{path}[{idx}]" if path else f"[{idx}]"
            _walk_node(
                item,
                path=item_path,
                current=current,
                enforce_key_epochs=enforce_key_epochs,
                deprecated_patterns=deprecated_patterns,
                approved_patterns=approved_patterns,
                deprecated_hits=deprecated_hits,
                expired_keys=expired_keys,
                found_approved=found_approved,
                findings=findings,
                audited_epoch_ids=audited_epoch_ids,
                parent_key_label=parent_key_label,
            )


def persist_pqc_drift_receipt(report: PqcDriftReport, receipt_path: Path | str) -> Path:
    """Persist a PQC drift report atomically via :func:`fractalpus.fs_atomic.atomic_write_json`."""
    target = Path(receipt_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, report.to_dict())
    return target


def audit_pqc_rollover_drift(
    manifest: Mapping[str, Any] | Any,
    *,
    now: datetime | None = None,
    policy: PqcRolloverPolicy | None = None,
    receipt_path: Path | str | None = None,
) -> PqcDriftReport:
    """Audit a manifest or CBOM structure for PQC key-rollover and crypto drift.

    Fails closed on malformed manifests, deprecated classical algorithms, and
    expired, overdue, not-yet-valid, or unparseable key-rotation epochs.
    """
    effective_policy = policy or PqcRolloverPolicy()
    current = _utc_now(now)
    checked_at = current.isoformat()
    effective_receipt = receipt_path if receipt_path is not None else effective_policy.receipt_path

    approved_list = [alg.strip().lower() for alg in effective_policy.approved_primitives if alg.strip()]
    deprecated_hits: list[str] = []
    expired_keys: list[str] = []
    missing_required_pqc: list[str] = []
    findings: list[str] = []
    found_approved: set[str] = set()

    if not isinstance(manifest, Mapping):
        findings.append("manifest_invalid")
        summary = "FAIL: manifest is not a mapping"
    else:
        deprecated_patterns = _compile_algorithm_patterns(effective_policy.deprecated_algorithms)
        approved_patterns = _compile_algorithm_patterns(effective_policy.approved_primitives)
        _walk_node(
            manifest,
            path="",
            current=current,
            enforce_key_epochs=effective_policy.enforce_key_epochs,
            deprecated_patterns=deprecated_patterns,
            approved_patterns=approved_patterns,
            deprecated_hits=deprecated_hits,
            expired_keys=expired_keys,
            found_approved=found_approved,
            findings=findings,
            audited_epoch_ids=set(),
        )
        if effective_policy.require_approved_pqc:
            for alg in approved_list:
                if alg not in found_approved:
                    missing_required_pqc.append(alg)
                    findings.append(f"missing_required_pqc:{alg}")

        for lifecycle_field in ("pqc_keys", "key_lifecycle_records"):
            raw_records = manifest.get(lifecycle_field)
            if isinstance(raw_records, (list, tuple)):
                lifecycle_report = audit_pqc_key_lifecycle(raw_records, now=current)
                for finding in lifecycle_report.findings:
                    if finding not in findings:
                        findings.append(finding)
                for exp_key in lifecycle_report.expired_keys:
                    if exp_key not in expired_keys:
                        expired_keys.append(exp_key)

        if findings:
            summary = f"FAIL: {len(findings)} PQC rollover/CBOM drift finding(s) detected"
        else:
            summary = "PASS: CNSA 2.0 / PQC rollover and CBOM posture compliant"

    passed = len(findings) == 0
    core_payload = {
        "schema_version": PQC_DRIFT_SCHEMA_VERSION,
        "passed": passed,
        "drift_findings": findings,
        "deprecated_hits": deprecated_hits,
        "expired_keys": expired_keys,
        "missing_required_pqc": missing_required_pqc,
        "approved_primitives": sorted(found_approved),
        "checked_at": checked_at,
        "summary": summary,
    }
    digest = _compute_receipt_sha256(core_payload)
    report = PqcDriftReport(
        schema_version=PQC_DRIFT_SCHEMA_VERSION,
        passed=passed,
        drift_findings=findings,
        deprecated_hits=deprecated_hits,
        expired_keys=expired_keys,
        missing_required_pqc=missing_required_pqc,
        approved_primitives=sorted(found_approved),
        checked_at=checked_at,
        summary=summary,
        receipt_sha256=digest,
        receipt_path=str(effective_receipt) if effective_receipt is not None else None,
    )
    if effective_receipt is not None:
        persist_pqc_drift_receipt(report, effective_receipt)
    return report
